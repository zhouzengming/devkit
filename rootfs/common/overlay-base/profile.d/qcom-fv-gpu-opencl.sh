# Qualcomm Adreno (Freedreno / Turnip) desktop & OpenCL compute policy (FV01 / FV04)
export GSK_RENDERER=gl
export MESA_EXTENSION_OVERRIDE="-EGL_EXT_buffer_age -EGL_KHR_partial_update -EGL_EXT_swap_buffers_with_damage -EGL_KHR_swap_buffers_with_damage"
export CLUTTER_PAINT=disable-clipped-redraws
export RUSTICL_ENABLE=freedreno
