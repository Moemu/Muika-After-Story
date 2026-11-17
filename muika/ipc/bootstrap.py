"""兼容既有的 ``python -m muika.ipc.bootstrap`` 启动方式。"""

from muika.runtime.bootstrap import main

if __name__ == "__main__":
    main()
