"""兼容既有的 ``python -m muika.ipc.supervisor`` 启动方式。"""

from muika.runtime.supervisor import main

if __name__ == "__main__":
    main()
