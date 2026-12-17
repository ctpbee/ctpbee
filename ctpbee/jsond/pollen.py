import json
from collections import defaultdict
from threading import Lock

from ctpbee.constant import enums, data_class, request_class
from ctpbee.jsond.tag import tags


class Mether:

    def __init_subclass__(cls, **kwargs):
        cls.labeling(tags)
        cls.add_enum(enums)
        cls.add_data_class(data_class)
        cls.add_request_class(request_class)
        cls._init_class_store()


class ProxyPollen(Mether):
    """
    +-------------------+---------------+--------------------+
    | Python            | JSON          |Pollen(Can change   |
    +===================+===============+====================+
    | dict              | object        |cls:Data,Request    |
    +-------------------+---------------+--------------------+
    | list, tuple,set   | array         |                    |
    +-------------------+---------------+--------------------+
    | str               | string        | Enum               |
    +-------------------+---------------+--------------------+
    | int, float        | number        |                    |
    +-------------------+---------------+--------------------+
    | True              | true          |                    |
    +-------------------+---------------+--------------------+
    | False             | false         |                    |
    +-------------------+---------------+--------------------+
    | None              | null          |                    |
    +-------------------+---------------+--------------------+
    |Datetime           | str(Datetime) | Datetime           |
    +-------------------+---------------+--------------------+
    """
    """
        str_can_to:用于筛选str转python类型时的tag类,存在str_tags
        default_tags:所有tag实例
        str_tags: ""
        enum_store:自定义Enum仓库
        data_class_store:自定义Data类仓库[BaseDataClass,BaseRequestClass]
        data_base_class:     BaseData
        request_base_class:  BaseRequest
    """
    str_can_to = ['enum', 'datetime']
    default_tags = dict()

    str_tags = dict()
    enum_store = dict()

    data_class_store = defaultdict(set)
    _extra_class_schemas = {}
    _schema_lock = Lock()
    data_base_class = None
    request_base_class = None
    tags = tags
    enums = enums
    data_class = data_class
    request_class = request_class

    @classmethod
    def _init_class_store(self):
        # 初始化 data_class_store
        data = data_class + request_class
        for cls in data:
            cls_name = cls.__name__
            attribute = set()
            for c in cls.__dict__['__annotations__']:
                if c.startswith("__") or c.startswith("create"):
                    continue
                attribute.add(c)
            self.data_class_store[cls] = attribute
            self._extra_class_schemas[cls] = ()

    @classmethod
    def labeling(self, tags: list):
        """
        添加tag类
        :param tags:
        :return:
        """
        if not isinstance(tags, list): raise TypeError("[^^]tags must list")
        for t in tags:
            self.default_tags[t.tag] = t(self)
            if t.tag in self.str_can_to:
                self.str_tags[t.tag] = t(self)

    @classmethod
    def add_enum(self, enums: list):
        """
        添加自定义Enum类属性值
        :param enums:
        :return:
        """
        if not isinstance(enums, list): raise TypeError("[^^]enums must list")
        for e in enums:
            for _, v in e.__members__.items():
                if v.value == "":
                    continue
                self.enum_store[v.value] = v

    @classmethod
    def add_data_class(self, data_class: list):
        """
        {cls_name:{attr1,attr2},} 模糊获取类变量属性
        :param data_class:
        :return:
        """
        if not isinstance(data_class, list): raise TypeError("[^^]data_class must list")
        self.data_base_class = data_class[0].__bases__

    @classmethod
    def add_request_class(self, request_class: list):
        """
        {cls_name:{attr1,attr2},} 模糊获取类变量属性
        :param request_class:
        :return:
        """
        if not isinstance(request_class, list): raise TypeError("[^^]request_class must list")
        self.request_base_class = request_class[0].__bases__

    @classmethod
    def update_data_class_store(self, data, keys=None):
        """
        在dumps时记录类实例的属性集合, 兼容不同适配器可能带有不同扩展字段的对象,
        使用不可变元组 + 锁保证并发线程安全, 不覆盖初始注解集合。
        :param data:  Dataclass或RequestClass实例
        :param keys:  可选的字段键集合(避免重复调用 _to_dict)
        :return:
        """
        cls = data.__class__
        base_schema = self.data_class_store.get(cls)
        if base_schema is None:
            return
        schema = frozenset(keys if keys is not None else data._to_dict().keys())
        if schema == base_schema:
            return
        existing = self._extra_class_schemas.get(cls, ())
        if schema in existing:
            return
        with self._schema_lock:
            existing = self._extra_class_schemas.get(cls, ())
            if schema not in existing:
                self._extra_class_schemas[cls] = existing + (schema,)

    @classmethod
    def find_tag(cls, value):
        """
        :param value:
        :return:
        """
        for t in cls.default_tags.values():
            if t.check(value):
                return t

    @classmethod
    def loads(cls, json_data):
        """
        to python
        :param value:
        :return:
        """
        if isinstance(json_data, str):
            json_data = json.loads(json_data)
        tag = cls.find_tag(json_data)
        if tag:
            return tag.to_pollen(json_data)

    @classmethod
    def dumps(cls, value):
        """
        to json
        :param value:
        :return:
        """
        tag = cls.find_tag(value)
        if tag:
            return json.dumps(tag.to_json(value), ensure_ascii=False)
