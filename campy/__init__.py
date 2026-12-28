"""HippoCampy — persistent AI memory.

``campy`` is the primary implementation package. The legacy ``sidequests``
package remains as a compatibility shim for one transition release.
"""

import os as _os

# B590: Disable ONNX Runtime usage telemetry before any submodule can import onnxruntime.
_os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
