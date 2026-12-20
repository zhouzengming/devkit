# SPDX-License-Identifier: GPL-2.0-only
# FV04 (QCS8550 / Adreno 740 a7xx) partial-redraw flicker mitigation
export GSK_RENDERER=gl
export MESA_EXTENSION_OVERRIDE="-EGL_EXT_buffer_age -EGL_KHR_partial_update -EGL_EXT_swap_buffers_with_damage -EGL_KHR_swap_buffers_with_damage"
export CLUTTER_PAINT=disable-clipped-redraws
