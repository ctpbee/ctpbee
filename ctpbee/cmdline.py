import shlex
import subprocess
import click


@click.group()
def cli():
    pass


def exec_command(password, command):
    args = shlex.split(command) if isinstance(command, str) else list(command)
    if password is not None:
        click.echo(f"exec: sudo {command}")
        subprocess.run(
            ["sudo", "-S", *args],
            input=f"{password}\n",
            universal_newlines=True,
            check=True,
        )
    else:
        click.echo(f"exec: {command}")
        subprocess.run(args, check=True)


def append_text_to_locale(password, text):
    if password is not None:
        click.echo(f"exec: sudo append {text!r} to /etc/locale.gen")
        subprocess.run(
            ["sudo", "-S", "sh", "-c", 'printf "%s\\n" "$1" >> /etc/locale.gen', "_", text],
            input=f"{password}\n",
            universal_newlines=True,
            check=True,
        )
    else:
        click.echo(f"exec: append {text!r} to /etc/locale.gen")
        with open("/etc/locale.gen", "a", encoding="utf-8") as f:
            f.write(f"{text}\n")


@click.command()
@click.option("--password", default=None, help="当前用户密码, 用以执行更新locale.gen文件")
def init_locale(password):
    append_text_to_locale(password=password, text="zh_CN.GB18030 GB18030")
    append_text_to_locale(password=password, text="en_US.UTF-8 UTF-8")
    append_text_to_locale(password=password, text="zh_CN.UTF-8 UTF-8")
    exec_command(password=password, command="locale-gen")


cli.add_command(init_locale)
