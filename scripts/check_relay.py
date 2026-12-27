"""兼容原来的 JSON 入口。安装版可直接使用 tt relay arm/verify --json。"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import cli
from core.relay import check, matches  # 保留脚本原有的 Python 调用入口


def main():
    return cli.main(["relay", *sys.argv[1:], "--json"])


if __name__ == "__main__":
    sys.exit(main())
