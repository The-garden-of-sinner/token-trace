"""桌面启动入口。spawn / forkserver 的扫描子进程无需初始化 HTTP 路由和页面。"""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from trace_server import main

    main()
