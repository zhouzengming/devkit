#!/usr/bin/env python3
"""Treat DSP EBADSTATE during FastRPC munmap as an already-released mapping."""

from __future__ import annotations

import pathlib
import sys

path = pathlib.Path(sys.argv[1])
text = path.read_text(encoding="utf-8")
if "FASTRPC_DSP_EBADSTATE" in text:
    print(f"already patched: {path}")
    raise SystemExit(0)

needle = "#define DSP_UNSUPPORTED_API (0x80000414)\n"
defines = (
    "#define DSP_UNSUPPORTED_API (0x80000414)\n"
    "/* DSP returned AEE_EBADSTATE: the target process mapping is already gone. */\n"
    "#define FASTRPC_DSP_EBADSTATE (0x8000040d)\n"
)
if needle not in text:
    raise SystemExit("DSP_UNSUPPORTED_API definition not found")
text = text.replace(needle, defines, 1)

old = '''\tif (!err) {
\t\tdev_dbg(dev, "unmmap\\tpt 0x%09lx OK\\n", buf->raddr);
\t\tfastrpc_buf_free(buf);
\t} else {
\t\tdev_err(dev, "unmmap\\tpt 0x%09lx ERROR\\n", buf->raddr);
\t}
'''
new = '''\t/*
\t * A DSP user PD can report EBADSTATE while tearing down after its process
\t * has already removed the remote mapping. Treat that response as an
\t * idempotent unmap and release the corresponding local buffer, otherwise
\t * the failed request is retained until device release and logs a false
\t * error.
\t */
\tif (!err || err == (int)FASTRPC_DSP_EBADSTATE) {
\t\tif (err)
\t\t\tdev_dbg(dev, "unmmap\\tpt 0x%09lx already released by DSP\\n",
\t\t\t\tbuf->raddr);
\t\telse
\t\t\tdev_dbg(dev, "unmmap\\tpt 0x%09lx OK\\n", buf->raddr);
\t\tfastrpc_buf_free(buf);
\t\terr = 0;
\t} else {
\t\tdev_err(dev, "unmmap\\tpt 0x%09lx ERROR (%d)\\n",
\t\t\tbuf->raddr, err);
\t}
'''
if old not in text:
    raise SystemExit("munmap implementation block not found")
text = text.replace(old, new, 1)
path.write_text(text, encoding="utf-8")
print(f"patched: {path}")