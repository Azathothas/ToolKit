# SPDX-License-Identifier: 0BSD
"""Pack the payload files again whose source changed. A packed file that still holds its source keeps its bytes."""

import base64
import gzip
import textwrap

from dot_bridge import cloud_worker_env as cloud

for name, rel in cloud.PACKED_FILES.items():
    target = cloud.SOURCE_DIR / rel
    source = next(path for path, payload, _ in cloud.PAYLOAD_FILES if payload == name)
    data = cloud._read_text(cloud.SOURCE_DIR / source).encode()
    if target.is_file() and gzip.decompress(base64.b64decode(target.read_text(encoding="ascii"))) == data:
        print(f"{rel}: unchanged")
        continue
    packed = base64.b64encode(gzip.compress(data, 9, mtime=0)).decode()
    target.write_text("\n".join(textwrap.wrap(packed, 100)) + "\n", encoding="ascii", newline="\n")
    print(f"{rel}: written. This makes a new setup: see tests/test_setup_recipe.py")
