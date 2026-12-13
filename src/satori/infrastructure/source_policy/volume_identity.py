"""Stable macOS filesystem UUID through a device-checked, open directory descriptor."""

import ctypes
import os
import struct
import sys
from collections.abc import Callable
from functools import cache
from pathlib import Path
from uuid import UUID

from satori.domain.source_policy import SourcePolicyError
from satori.infrastructure.artifacts import _bound_parent


def supported() -> bool:
    return sys.platform == "darwin"


@cache
def _darwin_reader() -> Callable[[int], str]:
    # Darwin <sys/attr.h>: struct attrlist with ATTR_VOL_INFO | ATTR_VOL_UUID.
    attrs = struct.pack("=HHIIIII", 5, 0, 0, 0x80000000 | 0x00040000, 0, 0, 0)
    getattrlist = ctypes.CDLL(None).fgetattrlist
    getattrlist.argtypes = (
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_ulong,
    )
    getattrlist.restype = ctypes.c_int

    def read(descriptor: int) -> str:
        result = ctypes.create_string_buffer(20)  # uint32 length followed by uuid_t.
        if getattrlist(descriptor, attrs, result, len(result), 0) != 0:
            raise SourcePolicyError("policy_volume_identity_unavailable")
        size, raw = struct.unpack("=I16s", result.raw)
        uuid = UUID(bytes=raw)
        if size != len(result) or not uuid.int:
            raise SourcePolicyError("policy_volume_identity_unavailable")
        return str(uuid)

    return read


def volume_uuid(member: Path, device: int) -> str:
    """Read the UUID of the same mounted filesystem as the validated policy files."""
    if not supported():
        raise SourcePolicyError("policy_volume_identity_unavailable")
    try:
        with _bound_parent(member, create=False) as (parent, _name):
            if os.fstat(parent).st_dev != device:
                raise SourcePolicyError("policy_volume_binding_invalid")
            return _darwin_reader()(parent)
    except (AttributeError, OSError):
        raise SourcePolicyError("policy_volume_identity_unavailable") from None
