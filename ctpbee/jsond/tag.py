import re
from datetime import datetime
from enum import Enum

TAG_ENUM = 'enum'
TAG_DICT = 'dict'
TAG_LIST = 'list'
TAG_TUPLE = 'tuple'
TAG_DATETIME = 'datetime'
TAG_BYTES = 'bytes'
TAG_STR = 'str'
TAG_NUM = 'num'
TAG_DATACLASS = 'dataclass'
TAG_NONE = 'none'
TAG_SET = 'set'


class PollenTag(object):
    def __init__(self, proxy):
        self.proxy = proxy

    def check(self, data):
        """检查类型"""
        pass

    def to_json(self, data):
        """转json"""
        pass

    def to_pollen(self, data):
        """转python"""
        pass


class TagDataClass(PollenTag):
    tag = TAG_DATACLASS

    def check(self, data):
        try:
            return isinstance(data, self.proxy.data_base_class) or isinstance(data, self.proxy.request_base_class)
        except TypeError:
            return False

    def match_data_class(self, data: dict):
        """
            dict匹配到相应类
        :param data:
        :return:
        """
        attrs = frozenset(data.keys())
        if len(attrs) < 1:
            return None
        for cls_name, cls_attr in self.proxy.data_class_store.items():
            if attrs == cls_attr:
                return cls_name
        for cls_name, schemas in self.proxy._extra_class_schemas.items():
            if schemas and attrs in schemas:
                return cls_name
        return None

    def to_json(self, data):
        """
        调用类_to_dict,同时更新data_class_store
        :param data:
        :return:
        """
        tag_dict = self.proxy.default_tags[TAG_DICT]
        res = data._to_dict()
        self.proxy.update_data_class_store(data, keys=res.keys())  # 更新
        return tag_dict.to_json(res)

    def to_pollen(self, data: list):
        """
        创建类实例:DataClass,RequestClass
        :param data:
        :return:
        """
        instance = data[0]._create_class(data[1])
        return instance


class TagEnum(PollenTag):
    tag = TAG_ENUM

    def check(self, data):
        return isinstance(data, Enum)

    def find_enum(self, data):
        """
        查找
        :param data:
        :return:
        """
        return self.proxy.enum_store.get(data, None)

    def to_json(self, data):
        return data.value

    def to_pollen(self, data):
        return self.find_enum(data)


class TagDict(PollenTag):
    tag = TAG_DICT

    def check(self, data):
        return isinstance(data, dict)

    def to_json(self, data: dict):
        """
        分解dict,逐项查找替换(构造新字典, 不原地篡改调用方数据)
        :param data:
        :return:
        """
        if data is None:
            return None
        result = {}
        for k, v in data.items():
            v_tag = self.proxy.find_tag(v)
            new_v = v_tag.to_json(v) if v_tag else v
            k_tag = self.proxy.find_tag(k)
            new_k = k_tag.to_json(k) if k_tag else k
            result[new_k] = new_v
        return result

    def to_pollen(self, data):
        """
        分解dict,逐项查找替换(构造新字典, 不原地篡改调用方数据)
        :param data:
        :return:
        """
        if data is None:
            return None
        tag_dataclass = self.proxy.default_tags[TAG_DATACLASS]
        cls_name = tag_dataclass.match_data_class(data)
        field_types = {}
        if cls_name is not None:
            for base in reversed(cls_name.__mro__):
                field_types.update(getattr(base, "__annotations__", {}))
        result = {}
        for k, val in data.items():
            value_ok = False
            new_v = val
            if cls_name is not None and isinstance(val, str) and k in field_types:
                ann = field_types[k]
                if isinstance(ann, type) and issubclass(ann, Enum):
                    try:
                        new_v = ann(val)
                    except ValueError:
                        new_v = val
                    value_ok = True
                elif ann is str:
                    value_ok = True
                elif ann is datetime:
                    dt = self.proxy.default_tags[TAG_DATETIME].to_pollen(val)
                    if dt is not None:
                        new_v = dt
                    value_ok = True
            if not value_ok:
                v_tag = self.proxy.find_tag(val)
                if v_tag:
                    new_v = v_tag.to_pollen(val)
            if cls_name is not None:
                new_k = k
            else:
                k_tag = self.proxy.find_tag(k)
                new_k = k_tag.to_pollen(k) if k_tag else k
            result[new_k] = new_v
        if cls_name:
            return tag_dataclass.to_pollen([cls_name, result])
        return result


class TagList(PollenTag):
    tag = TAG_LIST

    def check(self, data):
        return isinstance(data, list)

    def to_json(self, data):
        """
        遍历list(构造新列表, 不原地篡改调用方数据)
        :param data:
        :return:
        """
        if data is None:
            return None
        out = []
        for li in data:
            tag = self.proxy.find_tag(li)
            out.append(tag.to_json(li) if tag else li)
        return out

    def to_pollen(self, data):
        if data is None:
            return None
        out = []
        for li in data:
            tag = self.proxy.find_tag(li)
            out.append(tag.to_pollen(li) if tag else li)
        return out


class TagTuple(PollenTag):
    tag = TAG_TUPLE

    def check(self, data):
        return isinstance(data, tuple)

    def to_json(self, data):
        if data is None:
            return None
        out = []
        for li in data:
            tag = self.proxy.find_tag(li)
            out.append(tag.to_json(li) if tag else li)
        return tuple(out)

    def to_pollen(self, data):
        if data is None:
            return None
        out = []
        for li in data:
            tag = self.proxy.find_tag(li)
            out.append(tag.to_pollen(li) if tag else li)
        return tuple(out)


class TagSet(PollenTag):
    tag = TAG_SET

    def check(self, data):
        return isinstance(data, set)

    def to_json(self, data):
        if data is None:
            return None
        out = []
        for li in data:
            tag = self.proxy.find_tag(li)
            out.append(tag.to_json(li) if tag else li)
        return out

    def to_pollen(self, data):
        return data


class TagDatetime(PollenTag):
    tag = TAG_DATETIME
    patternForTimef = r'^\d{4}-\d{1,2}-\d{1,2}\s\d{1,2}:\d{1,2}:\d{1,2}\.\d+$'
    patternForTime = r'^\d{4}-\d{1,2}-\d{1,2}\s\d{1,2}:\d{1,2}:\d{1,2}$'

    def check(self, data):
        return isinstance(data, datetime)

    def to_json(self, data):
        if data is None: return
        if data.microsecond == 0:
            time_str = datetime.strftime(data, '%Y-%m-%d %H:%M:%S')
        else:
            time_str = datetime.strftime(data, '%Y-%m-%d %H:%M:%S.%f')
        return time_str

    def to_pollen(self, data):
        if re.match(self.patternForTimef, data):
            return datetime.strptime(data, '%Y-%m-%d %H:%M:%S.%f')
        if re.match(self.patternForTime, data):
            return datetime.strptime(data, '%Y-%m-%d %H:%M:%S')
        return None


class TagBytes(PollenTag):
    tag = TAG_BYTES

    def check(self, data):
        return isinstance(data, bytes)

    def to_json(self, data):
        return data.decode()

    def to_pollen(self, data):
        return data


class TagNum(PollenTag):
    tag = TAG_NUM

    def check(self, data):
        """bool: true == 1 ; false == 0"""
        return isinstance(data, int) or isinstance(data, float)

    def to_json(self, data):
        return data

    def to_pollen(self, data):
        return data


class TagNone(PollenTag):
    tag = TAG_NONE

    def check(self, data):
        return data is None

    def to_json(self, data):
        return data

    def to_pollen(self, data):
        return data


class TagStr(PollenTag):
    tag = TAG_STR

    def check(self, data):
        return isinstance(data, str)

    def to_json(self, data):
        return data

    def to_pollen(self, data):
        """
        字符不能准确判断,但能缩小范围:Enum,Datetime或Int
        :param data:
        :return:
        """
        for s in self.proxy.str_tags.values():
            res = s.to_pollen(data)
            if res is not None: return res
        return data


tags = [
    TagStr,
    TagDict,
    TagDataClass,
    TagEnum,
    TagDatetime,
    TagList,
    TagTuple,
    TagNum,
    TagBytes,
    TagNone,
    TagSet
]
