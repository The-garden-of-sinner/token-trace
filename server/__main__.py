"""桌面启动入口。spawn / forkserver 的扫描子进程无需初始化 HTTP 路由和页面。"""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if (sys.platform.startswith("linux")
            and not os.environ.get("TRACE_FORCE_SPAWN")
            and not os.environ.get("TRACE_NO_PARALLEL")
            and not any(f in sys.argv[1:] for f in ("-h", "--help", "--version"))):
        import threading

        def _prestart_forkserver():
            try:
                import multiprocessing
                from multiprocessing import forkserver
                ctx = multiprocessing.get_context("forkserver")
                ctx.set_forkserver_preload(["gen_trace", "sources.codex", "sources._zstd", "core.bloom"])
                forkserver.ensure_running()
            except Exception:
                pass

        threading.Thread(target=_prestart_forkserver, name="forkserver-prewarm", daemon=True).start()
    from trace_server import main

    main()
