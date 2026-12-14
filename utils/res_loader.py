import os
import json
import pickle
import tempfile
from PIL import Image

res = {}
data_dir = "./resources/data"
img_dir = "./resources/swirlnoisetexture"
cache_path = os.path.join(os.path.dirname(data_dir), ".res_cache.pkl")
_CACHE_VERSION = 1


def convert_lists_to_tuples(obj):
    if isinstance(obj, list):
        return tuple(convert_lists_to_tuples(item) for item in obj)
    elif isinstance(obj, dict):
        return {key: convert_lists_to_tuples(value) for key, value in obj.items()}
    else:
        return obj


def _source_signature():
    entries = []
    for directory in (data_dir, img_dir):
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name)
            stat = os.stat(path)
            entries.append((path, stat.st_mtime_ns, stat.st_size))
    return (_CACHE_VERSION, tuple(entries))


def _load_from_json():
    loaded = {}
    for f in os.listdir(data_dir):
        with open(os.path.join(data_dir, f), "r", encoding="UTF-8") as jf:
            loaded[f.split(".")[0]] = json.load(jf)
    for f in os.listdir(img_dir):
        loaded[f] = Image.open(os.path.join(img_dir, f)).convert("RGBA")
    for key in loaded:
        loaded[key] = convert_lists_to_tuples(loaded[key])
    return loaded


def _write_cache(signature, loaded):
    fd, tmp_path = tempfile.mkstemp(
        prefix=".res_cache.", suffix=".tmp", dir=os.path.dirname(cache_path)
    )
    try:
        with os.fdopen(fd, "wb") as cf:
            pickle.dump((signature, loaded), cf, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp_path, cache_path)
    finally:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def _load_res():
    signature = _source_signature()
    try:
        with open(cache_path, "rb") as cf:
            cached_signature, cached = pickle.load(cf)
        if cached_signature == signature and isinstance(cached, dict):
            return cached
    except Exception:
        pass
    loaded = _load_from_json()
    try:
        _write_cache(signature, loaded)
    except Exception:
        pass
    return loaded


def init():
    global res
    loaded = _load_res()
    for key, value in loaded.items():
        res[key] = value
    for key in res:
        res[key] = convert_lists_to_tuples(res[key])


def rebuild_cache():
    """Force a cache rebuild from the JSON/PNG sources."""
    signature = _source_signature()
    loaded = _load_from_json()
    _write_cache(signature, loaded)
    return cache_path
