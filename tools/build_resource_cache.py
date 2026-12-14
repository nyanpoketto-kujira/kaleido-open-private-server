import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils import res_loader


if __name__ == "__main__":
    path = res_loader.rebuild_cache()
    print(f"rebuilt {path} ({os.path.getsize(path)} bytes)")
