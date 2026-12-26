"""Low-level D3D11, DXGI, DirectComposition, and Win32 helpers via ctypes."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt

# HRESULTs
DXGI_ERROR_ACCESS_LOST = 0x887A0026
DXGI_ERROR_WAIT_TIMEOUT = 0x887A0027
DXGI_ERROR_DEVICE_REMOVED = 0x887A0005

# D3D11 constants
D3D_DRIVER_TYPE_HARDWARE = 1
D3D11_CREATE_DEVICE_BGRA_SUPPORT = 0x20
D3D11_SDK_VERSION = 7

DXGI_FORMAT_UNKNOWN = 0
DXGI_FORMAT_R32G32B32A32_FLOAT = 2
DXGI_FORMAT_R32G32_FLOAT = 16
DXGI_FORMAT_R16G16B16A16_FLOAT = 10
DXGI_FORMAT_B8G8R8A8_UNORM = 87
DXGI_FORMAT_R8G8B8A8_UNORM = 28

D3D11_USAGE_DEFAULT = 0
D3D11_USAGE_DYNAMIC = 2
D3D11_USAGE_STAGING = 3

D3D11_BIND_VERTEX_BUFFER = 0x1
D3D11_BIND_CONSTANT_BUFFER = 0x4
D3D11_BIND_SHADER_RESOURCE = 0x8
D3D11_BIND_RENDER_TARGET = 0x20

D3D11_RESOURCE_MISC_BUFFER_STRUCTURED = 0x40

D3D11_CPU_ACCESS_WRITE = 0x10000
D3D11_CPU_ACCESS_READ = 0x20000

D3D11_MAP_READ = 1
D3D11_MAP_WRITE_DISCARD = 4

D3D11_FILTER_MIN_MAG_MIP_LINEAR = 0x15
D3D11_TEXTURE_ADDRESS_CLAMP = 3

D3D11_BLEND_ZERO = 1
D3D11_BLEND_ONE = 2
D3D11_BLEND_INV_SRC_ALPHA = 6
D3D11_BLEND_OP_ADD = 1
D3D11_COLOR_WRITE_ENABLE_ALL = 0xF

D3D11_PRIMITIVE_TOPOLOGY_TRIANGLESTRIP = 5
D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST = 4

D3DCOMPILE_OPTIMIZATION_LEVEL3 = 1 << 15

# DXGI swap chain
DXGI_USAGE_RENDER_TARGET_OUTPUT = 0x20
DXGI_SCALING_STRETCH = 0
DXGI_SWAP_EFFECT_FLIP_SEQUENTIAL = 3
DXGI_ALPHA_MODE_PREMULTIPLIED = 1
DXGI_SWAP_CHAIN_FLAG_FRAME_LATENCY_WAITABLE_OBJECT = 0x40

# Win32 window constants
WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOREDIRECTIONBITMAP = 0x00200000
WS_EX_NOACTIVATE = 0x08000000
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
WDA_EXCLUDEFROMCAPTURE = 0x00000011
WDA_NONE = 0
PM_REMOVE = 1
WAIT_OBJECT_0 = 0

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD),
        ("Data2", wt.WORD),
        ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, s: str) -> GUID:
        parts = s.strip("{}").split("-")
        b = bytes.fromhex(parts[3] + parts[4])
        return cls(
            int(parts[0], 16),
            int(parts[1], 16),
            int(parts[2], 16),
            (ctypes.c_ubyte * 8)(*b),
        )


IID_IDXGIDevice = GUID.from_str("{54ec77fa-1377-44e6-8c32-88fd5f44c84c}")
IID_IDXGIFactory2 = GUID.from_str("{50c83a1c-e072-4c48-87b0-3630fa36a6d0}")
IID_IDXGIOutput1 = GUID.from_str("{00cddea8-939b-4b83-a340-a685226666cc}")
IID_IDXGISwapChain2 = GUID.from_str("{a8be2ac4-199f-4946-b331-79599fb98de7}")
IID_IDCompositionDevice = GUID.from_str("{C37EA93A-E7AA-450D-B16F-9746CB0407F3}")
IID_ID3D11Texture2D = GUID.from_str("{6f15aaf2-d208-4e89-9ab4-489535d34f9c}")


class DXGI_SAMPLE_DESC(ctypes.Structure):
    _fields_ = [("Count", wt.UINT), ("Quality", wt.UINT)]


class DXGI_SWAP_CHAIN_DESC1(ctypes.Structure):
    _fields_ = [
        ("Width", wt.UINT),
        ("Height", wt.UINT),
        ("Format", wt.UINT),
        ("Stereo", wt.BOOL),
        ("SampleDesc", DXGI_SAMPLE_DESC),
        ("BufferUsage", wt.UINT),
        ("BufferCount", wt.UINT),
        ("Scaling", wt.UINT),
        ("SwapEffect", wt.UINT),
        ("AlphaMode", wt.UINT),
        ("Flags", wt.UINT),
    ]


class D3D11_TEXTURE2D_DESC(ctypes.Structure):
    _fields_ = [
        ("Width", wt.UINT),
        ("Height", wt.UINT),
        ("MipLevels", wt.UINT),
        ("ArraySize", wt.UINT),
        ("Format", wt.UINT),
        ("SampleDesc", DXGI_SAMPLE_DESC),
        ("Usage", wt.UINT),
        ("BindFlags", wt.UINT),
        ("CPUAccessFlags", wt.UINT),
        ("MiscFlags", wt.UINT),
    ]


class D3D11_BUFFER_DESC(ctypes.Structure):
    _fields_ = [
        ("ByteWidth", wt.UINT),
        ("Usage", wt.UINT),
        ("BindFlags", wt.UINT),
        ("CPUAccessFlags", wt.UINT),
        ("MiscFlags", wt.UINT),
        ("StructureByteStride", wt.UINT),
    ]


class D3D11_SUBRESOURCE_DATA(ctypes.Structure):
    _fields_ = [
        ("pSysMem", ctypes.c_void_p),
        ("SysMemPitch", wt.UINT),
        ("SysMemSlicePitch", wt.UINT),
    ]


class D3D11_MAPPED_SUBRESOURCE(ctypes.Structure):
    _fields_ = [
        ("pData", ctypes.c_void_p),
        ("RowPitch", wt.UINT),
        ("DepthPitch", wt.UINT),
    ]


class D3D11_VIEWPORT(ctypes.Structure):
    _fields_ = [
        ("TopLeftX", ctypes.c_float),
        ("TopLeftY", ctypes.c_float),
        ("Width", ctypes.c_float),
        ("Height", ctypes.c_float),
        ("MinDepth", ctypes.c_float),
        ("MaxDepth", ctypes.c_float),
    ]


class D3D11_RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class D3D11_BOX(ctypes.Structure):
    _fields_ = [
        ("left", wt.UINT),
        ("top", wt.UINT),
        ("front", wt.UINT),
        ("right", wt.UINT),
        ("bottom", wt.UINT),
        ("back", wt.UINT),
    ]


class D3D11_SAMPLER_DESC(ctypes.Structure):
    _fields_ = [
        ("Filter", wt.UINT),
        ("AddressU", wt.UINT),
        ("AddressV", wt.UINT),
        ("AddressW", wt.UINT),
        ("MipLODBias", ctypes.c_float),
        ("MaxAnisotropy", wt.UINT),
        ("ComparisonFunc", wt.UINT),
        ("BorderColor", ctypes.c_float * 4),
        ("MinLOD", ctypes.c_float),
        ("MaxLOD", ctypes.c_float),
    ]


class D3D11_RENDER_TARGET_BLEND_DESC(ctypes.Structure):
    _fields_ = [
        ("BlendEnable", wt.BOOL),
        ("SrcBlend", wt.UINT),
        ("DestBlend", wt.UINT),
        ("BlendOp", wt.UINT),
        ("SrcBlendAlpha", wt.UINT),
        ("DestBlendAlpha", wt.UINT),
        ("BlendOpAlpha", wt.UINT),
        ("RenderTargetWriteMask", ctypes.c_ubyte),
    ]


class D3D11_BLEND_DESC(ctypes.Structure):
    _fields_ = [
        ("AlphaToCoverageEnable", wt.BOOL),
        ("IndependentBlendEnable", wt.BOOL),
        ("RenderTarget", D3D11_RENDER_TARGET_BLEND_DESC * 8),
    ]


class D3D11_INPUT_ELEMENT_DESC(ctypes.Structure):
    _fields_ = [
        ("SemanticName", ctypes.c_char_p),
        ("SemanticIndex", wt.UINT),
        ("Format", wt.UINT),
        ("InputSlot", wt.UINT),
        ("AlignedByteOffset", wt.UINT),
        ("InputSlotClass", wt.UINT),
        ("InstanceDataStepRate", wt.UINT),
    ]


class DXGI_OUTDUPL_FRAME_INFO(ctypes.Structure):
    _fields_ = [
        ("LastPresentTime", ctypes.c_int64),
        ("LastMouseUpdateTime", ctypes.c_int64),
        ("AccumulatedFrames", wt.UINT),
        ("RectsCoalesced", wt.BOOL),
        ("ProtectedContentMaskedOut", wt.BOOL),
        ("PointerPosition_x", ctypes.c_long),
        ("PointerPosition_y", ctypes.c_long),
        ("PointerPosition_visible", wt.BOOL),
        ("TotalMetadataBufferSize", wt.UINT),
        ("PointerShapeBufferSize", wt.UINT),
    ]


class DXGI_OUTPUT_DESC(ctypes.Structure):
    _fields_ = [
        ("DeviceName", wt.WCHAR * 32),
        ("DesktopCoordinates", D3D11_RECT),
        ("AttachedToDesktop", wt.BOOL),
        ("Rotation", wt.UINT),
        ("Monitor", wt.HMONITOR),
    ]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HICON),
    ]


# DLLs and explicit signatures
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
d3d11 = ctypes.WinDLL("d3d11")
dcomp = ctypes.WinDLL("dcomp")
d3dcompiler = ctypes.WinDLL("d3dcompiler_47")

user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wt.ATOM
user32.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
user32.UnregisterClassW.restype = wt.BOOL
user32.CreateWindowExW.argtypes = [
    wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID,
]
user32.CreateWindowExW.restype = wt.HWND
user32.DestroyWindow.argtypes = [wt.HWND]
user32.DestroyWindow.restype = wt.BOOL
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.ShowWindow.restype = wt.BOOL
user32.SetWindowDisplayAffinity.argtypes = [wt.HWND, wt.DWORD]
user32.SetWindowDisplayAffinity.restype = wt.BOOL
user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
user32.SetWindowPos.restype = wt.BOOL
user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
user32.PeekMessageW.restype = wt.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
user32.TranslateMessage.restype = wt.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
user32.DispatchMessageW.restype = LRESULT

kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
kernel32.GetModuleHandleW.restype = wt.HMODULE
kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
kernel32.WaitForSingleObject.restype = wt.DWORD
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CloseHandle.restype = wt.BOOL

d3d11.D3D11CreateDevice.argtypes = [
    ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wt.UINT,
    ctypes.c_void_p, wt.UINT, wt.UINT,
    ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.UINT), ctypes.POINTER(ctypes.c_void_p),
]
d3d11.D3D11CreateDevice.restype = ctypes.c_long

dcomp.DCompositionCreateDevice.argtypes = [
    ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
]
dcomp.DCompositionCreateDevice.restype = ctypes.c_long

d3dcompiler.D3DCompile.argtypes = [
    ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p,
    ctypes.c_void_p, ctypes.c_void_p,
    ctypes.c_char_p, ctypes.c_char_p,
    wt.UINT, wt.UINT,
    ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
]
d3dcompiler.D3DCompile.restype = ctypes.c_long


def vtbl_fn(ptr: ctypes.c_void_p, idx: int, restype, *argtypes):
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[idx])


def release(ptr: ctypes.c_void_p | None) -> None:
    if ptr and ptr.value:
        vtbl_fn(ptr, 2, ctypes.c_ulong)(ptr)
        ptr.value = None


def check_hr(hr: int, label: str) -> None:
    if hr < 0:
        raise OSError(hr, f"{label} failed: 0x{hr & 0xFFFFFFFF:08X}")


def qi(ptr: ctypes.c_void_p, iid: GUID) -> ctypes.c_void_p:
    out = ctypes.c_void_p()
    hr = vtbl_fn(ptr, 0, ctypes.c_long, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))(
        ptr, ctypes.byref(iid), ctypes.byref(out)
    )
    check_hr(hr, "QueryInterface")
    return out


def blob_bytes(blob: ctypes.c_void_p) -> bytes:
    ptr = vtbl_fn(blob, 3, ctypes.c_void_p)(blob)
    size = vtbl_fn(blob, 4, ctypes.c_size_t)(blob)
    return ctypes.string_at(ptr, size)


def compile_hlsl(source: bytes, entry: str, target: str, source_name: str = "wake.hlsl") -> bytes:
    code = ctypes.c_void_p()
    err = ctypes.c_void_p()
    hr = d3dcompiler.D3DCompile(
        source, len(source), source_name.encode("utf-8"),
        None, None,
        entry.encode("ascii"), target.encode("ascii"),
        D3DCOMPILE_OPTIMIZATION_LEVEL3, 0,
        ctypes.byref(code), ctypes.byref(err),
    )
    try:
        if hr < 0:
            msg = blob_bytes(err).decode("utf-8", errors="replace") if err.value else f"0x{hr & 0xFFFFFFFF:08X}"
            raise RuntimeError(f"HLSL compile failed for {entry} ({target}):\n{msg}")
        return blob_bytes(code)
    finally:
        release(err)
        release(code)


class Device:
    """Owns the D3D11 device, immediate context, DXGI factory, and DComp device."""

    def __init__(self, *, with_dcomp: bool = True) -> None:
        self.device = ctypes.c_void_p()
        self.context = ctypes.c_void_p()
        self.dxgi_device = ctypes.c_void_p()
        self.adapter = ctypes.c_void_p()
        self.factory = ctypes.c_void_p()
        self.dcomp = ctypes.c_void_p()
        self.feature_level = 0
        try:
            fl = wt.UINT()
            hr = d3d11.D3D11CreateDevice(
                None, D3D_DRIVER_TYPE_HARDWARE, None, D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                None, 0, D3D11_SDK_VERSION,
                ctypes.byref(self.device), ctypes.byref(fl), ctypes.byref(self.context),
            )
            check_hr(hr, "D3D11CreateDevice")
            self.feature_level = fl.value

            self.dxgi_device = qi(self.device, IID_IDXGIDevice)
            check_hr(
                vtbl_fn(self.dxgi_device, 7, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(
                    self.dxgi_device, ctypes.byref(self.adapter)
                ),
                "IDXGIDevice::GetAdapter",
            )
            check_hr(
                vtbl_fn(self.adapter, 6, ctypes.c_long, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))(
                    self.adapter, ctypes.byref(IID_IDXGIFactory2), ctypes.byref(self.factory)
                ),
                "IDXGIAdapter::GetParent(IDXGIFactory2)",
            )
            if with_dcomp:
                check_hr(
                    dcomp.DCompositionCreateDevice(
                        self.dxgi_device, ctypes.byref(IID_IDCompositionDevice), ctypes.byref(self.dcomp)
                    ),
                    "DCompositionCreateDevice",
                )
        except Exception:
            self.close()
            raise

        self._bind_common_vtbl()

    def _bind_common_vtbl(self) -> None:
        c = self.context
        self.ctx_vs_set_cb = vtbl_fn(c, 7, None, wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_void_p))
        self.ctx_ps_set_srv = vtbl_fn(c, 8, None, wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_void_p))
        self.ctx_ps_set_shader = vtbl_fn(c, 9, None, ctypes.c_void_p, ctypes.c_void_p, wt.UINT)
        self.ctx_ps_set_sampler = vtbl_fn(c, 10, None, wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_void_p))
        self.ctx_vs_set_shader = vtbl_fn(c, 11, None, ctypes.c_void_p, ctypes.c_void_p, wt.UINT)
        self.ctx_draw_instanced = vtbl_fn(c, 21, None, wt.UINT, wt.UINT, wt.UINT, wt.UINT)
        self.ctx_draw = vtbl_fn(c, 13, None, wt.UINT, wt.UINT)
        self.ctx_map = vtbl_fn(c, 14, ctypes.c_long, ctypes.c_void_p, wt.UINT, wt.UINT, wt.UINT, ctypes.POINTER(D3D11_MAPPED_SUBRESOURCE))
        self.ctx_unmap = vtbl_fn(c, 15, None, ctypes.c_void_p, wt.UINT)
        self.ctx_ps_set_cb = vtbl_fn(c, 16, None, wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_void_p))
        self.ctx_ia_set_layout = vtbl_fn(c, 17, None, ctypes.c_void_p)
        self.ctx_ia_set_vb = vtbl_fn(c, 18, None, wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.UINT), ctypes.POINTER(wt.UINT))
        self.ctx_vs_set_srv = vtbl_fn(c, 25, None, wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_void_p))
        self.ctx_ia_set_topo = vtbl_fn(c, 24, None, wt.UINT)
        self.ctx_om_set_rt = vtbl_fn(c, 33, None, wt.UINT, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p)
        self.ctx_om_set_blend = vtbl_fn(c, 35, None, ctypes.c_void_p, ctypes.POINTER(ctypes.c_float), wt.UINT)
        self.ctx_rs_set_vp = vtbl_fn(c, 44, None, wt.UINT, ctypes.POINTER(D3D11_VIEWPORT))
        self.ctx_rs_set_scissor = vtbl_fn(c, 45, None, wt.UINT, ctypes.POINTER(D3D11_RECT))
        self.ctx_copy_res = vtbl_fn(c, 47, None, ctypes.c_void_p, ctypes.c_void_p)
        self.ctx_update_sub = vtbl_fn(c, 48, None, ctypes.c_void_p, wt.UINT, ctypes.POINTER(D3D11_BOX), ctypes.c_void_p, wt.UINT, wt.UINT)
        self.ctx_clear_rtv = vtbl_fn(c, 50, None, ctypes.c_void_p, ctypes.POINTER(ctypes.c_float))
        self.ctx_flush = vtbl_fn(c, 111, None)

    def create_buffer(
        self, byte_width: int, bind_flags: int, *,
        dynamic: bool = True, data: bytes | None = None,
        misc_flags: int = 0, stride: int = 0,
    ) -> ctypes.c_void_p:
        usage = D3D11_USAGE_DYNAMIC if dynamic else D3D11_USAGE_DEFAULT
        cpu = D3D11_CPU_ACCESS_WRITE if dynamic else 0
        desc = D3D11_BUFFER_DESC(byte_width, usage, bind_flags, cpu, misc_flags, stride)
        init_ptr = None
        if data is not None:
            buf = ctypes.create_string_buffer(data, len(data))
            sub = D3D11_SUBRESOURCE_DATA(ctypes.cast(buf, ctypes.c_void_p), 0, 0)
            init_ptr = ctypes.byref(sub)
        out = ctypes.c_void_p()
        hr = vtbl_fn(
            self.device, 3, ctypes.c_long,
            ctypes.POINTER(D3D11_BUFFER_DESC), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        )(self.device, ctypes.byref(desc), init_ptr, ctypes.byref(out))
        check_hr(hr, "CreateBuffer")
        return out

    def create_texture2d(
        self, width: int, height: int, fmt: int = DXGI_FORMAT_B8G8R8A8_UNORM, *,
        bind_flags: int = D3D11_BIND_SHADER_RESOURCE,
        usage: int = D3D11_USAGE_DEFAULT,
        cpu_access: int = 0,
        data: bytes | None = None,
        pitch: int = 0,
    ) -> ctypes.c_void_p:
        desc = D3D11_TEXTURE2D_DESC(width, height, 1, 1, fmt, DXGI_SAMPLE_DESC(1, 0), usage, bind_flags, cpu_access, 0)
        init_ptr = None
        if data is not None:
            buf = ctypes.create_string_buffer(data, len(data))
            sub = D3D11_SUBRESOURCE_DATA(ctypes.cast(buf, ctypes.c_void_p), pitch or (width * 4), 0)
            init_ptr = ctypes.byref(sub)
        out = ctypes.c_void_p()
        hr = vtbl_fn(
            self.device, 5, ctypes.c_long,
            ctypes.POINTER(D3D11_TEXTURE2D_DESC), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        )(self.device, ctypes.byref(desc), init_ptr, ctypes.byref(out))
        check_hr(hr, "CreateTexture2D")
        return out

    def create_srv(self, res: ctypes.c_void_p) -> ctypes.c_void_p:
        out = ctypes.c_void_p()
        hr = vtbl_fn(
            self.device, 7, ctypes.c_long,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        )(self.device, res, None, ctypes.byref(out))
        check_hr(hr, "CreateShaderResourceView")
        return out

    def create_buffer_srv(self, buf: ctypes.c_void_p, num_elements: int) -> ctypes.c_void_p:
        class _BufDesc(ctypes.Structure):
            _fields_ = [("FirstElement", wt.UINT), ("NumElements", wt.UINT)]

        class _SRVDesc(ctypes.Structure):
            _fields_ = [("Format", wt.UINT), ("ViewDimension", wt.UINT), ("Buffer", _BufDesc)]

        desc = _SRVDesc(DXGI_FORMAT_UNKNOWN, 1, _BufDesc(0, num_elements))  # D3D11_SRV_DIMENSION_BUFFER = 1
        out = ctypes.c_void_p()
        hr = vtbl_fn(
            self.device, 7, ctypes.c_long,
            ctypes.c_void_p, ctypes.POINTER(_SRVDesc), ctypes.POINTER(ctypes.c_void_p),
        )(self.device, buf, ctypes.byref(desc), ctypes.byref(out))
        check_hr(hr, "CreateShaderResourceView(Buffer)")
        return out

    def create_rtv(self, tex: ctypes.c_void_p) -> ctypes.c_void_p:
        out = ctypes.c_void_p()
        hr = vtbl_fn(
            self.device, 9, ctypes.c_long,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        )(self.device, tex, None, ctypes.byref(out))
        check_hr(hr, "CreateRenderTargetView")
        return out

    def create_vs(self, bytecode: bytes) -> ctypes.c_void_p:
        out = ctypes.c_void_p()
        hr = vtbl_fn(
            self.device, 12, ctypes.c_long,
            ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        )(self.device, bytecode, len(bytecode), None, ctypes.byref(out))
        check_hr(hr, "CreateVertexShader")
        return out

    def create_ps(self, bytecode: bytes) -> ctypes.c_void_p:
        out = ctypes.c_void_p()
        hr = vtbl_fn(
            self.device, 15, ctypes.c_long,
            ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        )(self.device, bytecode, len(bytecode), None, ctypes.byref(out))
        check_hr(hr, "CreatePixelShader")
        return out

    def create_blend_state(self, *, enable: bool = True, src: int = D3D11_BLEND_ONE, dst: int = D3D11_BLEND_INV_SRC_ALPHA) -> ctypes.c_void_p:
        desc = D3D11_BLEND_DESC()
        rt = desc.RenderTarget[0]
        rt.BlendEnable = 1 if enable else 0
        rt.SrcBlend = src
        rt.DestBlend = dst
        rt.BlendOp = D3D11_BLEND_OP_ADD
        rt.SrcBlendAlpha = src
        rt.DestBlendAlpha = dst
        rt.BlendOpAlpha = D3D11_BLEND_OP_ADD
        rt.RenderTargetWriteMask = D3D11_COLOR_WRITE_ENABLE_ALL
        out = ctypes.c_void_p()
        hr = vtbl_fn(
            self.device, 20, ctypes.c_long,
            ctypes.POINTER(D3D11_BLEND_DESC), ctypes.POINTER(ctypes.c_void_p),
        )(self.device, ctypes.byref(desc), ctypes.byref(out))
        check_hr(hr, "CreateBlendState")
        return out

    def create_sampler(self) -> ctypes.c_void_p:
        desc = D3D11_SAMPLER_DESC(
            D3D11_FILTER_MIN_MAG_MIP_LINEAR,
            D3D11_TEXTURE_ADDRESS_CLAMP,
            D3D11_TEXTURE_ADDRESS_CLAMP,
            D3D11_TEXTURE_ADDRESS_CLAMP,
            0.0, 1, 1, (ctypes.c_float * 4)(0.0, 0.0, 0.0, 0.0), 0.0, 3.402823e38,
        )
        out = ctypes.c_void_p()
        hr = vtbl_fn(
            self.device, 23, ctypes.c_long,
            ctypes.POINTER(D3D11_SAMPLER_DESC), ctypes.POINTER(ctypes.c_void_p),
        )(self.device, ctypes.byref(desc), ctypes.byref(out))
        check_hr(hr, "CreateSamplerState")
        return out

    def write_dynamic(self, buf: ctypes.c_void_p, data: bytes | bytearray | memoryview | ctypes.Array, size: int = 0) -> None:
        mapped = D3D11_MAPPED_SUBRESOURCE()
        check_hr(self.ctx_map(self.context, buf, 0, D3D11_MAP_WRITE_DISCARD, 0, ctypes.byref(mapped)), "Map")
        if isinstance(data, bytes):
            ctypes.memmove(mapped.pData, data, size or len(data))
        elif isinstance(data, bytearray):
            n = size or len(data)
            cbuf = (ctypes.c_char * n).from_buffer(data)
            ctypes.memmove(mapped.pData, cbuf, n)
        elif isinstance(data, memoryview):
            n = size or len(data)
            ctypes.memmove(mapped.pData, data.tobytes()[:n], n)
        else:
            ctypes.memmove(mapped.pData, ctypes.byref(data), size or ctypes.sizeof(data))
        self.ctx_unmap(self.context, buf, 0)

    def read_texture_bgra(self, tex: ctypes.c_void_p, width: int, height: int) -> bytes:
        staging = self.create_texture2d(
            width, height, DXGI_FORMAT_B8G8R8A8_UNORM,
            bind_flags=0, usage=D3D11_USAGE_STAGING, cpu_access=D3D11_CPU_ACCESS_READ,
        )
        try:
            self.ctx_copy_res(self.context, staging, tex)
            mapped = D3D11_MAPPED_SUBRESOURCE()
            check_hr(self.ctx_map(self.context, staging, 0, D3D11_MAP_READ, 0, ctypes.byref(mapped)), "Map staging")
            row_bytes = width * 4
            try:
                if mapped.RowPitch == row_bytes:
                    return ctypes.string_at(mapped.pData, row_bytes * height)
                out = bytearray(row_bytes * height)
                for y in range(height):
                    src = mapped.pData + y * mapped.RowPitch
                    out[y * row_bytes : (y + 1) * row_bytes] = ctypes.string_at(src, row_bytes)
                return bytes(out)
            finally:
                self.ctx_unmap(self.context, staging, 0)
        finally:
            release(staging)

    def close(self) -> None:
        release(self.dcomp)
        release(self.factory)
        release(self.adapter)
        release(self.dxgi_device)
        release(self.context)
        release(self.device)


def _default_wndproc(hwnd, msg, wparam, lparam):
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


_WNDPROC_CB = WNDPROC(_default_wndproc)
_CLASS_NAME = "WinCUAWakeOverlay"
_class_refcount = 0


def _acquire_window_class() -> int:
    global _class_refcount
    hinst = kernel32.GetModuleHandleW(None)
    if _class_refcount == 0:
        wc = WNDCLASSEXW(
            ctypes.sizeof(WNDCLASSEXW), 0, _WNDPROC_CB, 0, 0, hinst,
            None, None, None, None, _CLASS_NAME, None,
        )
        atom = user32.RegisterClassExW(ctypes.byref(wc))
        if not atom and ctypes.get_last_error() != 1410:  # ERROR_CLASS_ALREADY_EXISTS
            raise OSError(f"RegisterClassExW failed: {ctypes.get_last_error()}")
    _class_refcount += 1
    return hinst


def _release_window_class() -> None:
    global _class_refcount
    if _class_refcount > 0:
        _class_refcount -= 1
        if _class_refcount == 0:
            hinst = kernel32.GetModuleHandleW(None)
            user32.UnregisterClassW(_CLASS_NAME, hinst)




class DesktopDuplicator:
    """DXGI desktop duplication for a single output rect.

    Keeps the latest acquired desktop texture; ignores mouse-only updates.
    Handles DXGI_ERROR_ACCESS_LOST quietly by recreating on later calls.
    """

    def __init__(self, dev: Device, mon_x: int, mon_y: int, mon_w: int, mon_h: int) -> None:
        self.dev = dev
        self.mon_x = mon_x
        self.mon_y = mon_y
        self.mon_w = mon_w
        self.mon_h = mon_h
        self.dupl = ctypes.c_void_p()
        self.tex = ctypes.c_void_p()
        self.srv = ctypes.c_void_p()
        self.has_frame = False
        self.unavailable = False
        self._last_retry = float("-inf")
        self._output1 = self._find_output1()
        self.unavailable = not self._output1.value

    def _find_output1(self) -> ctypes.c_void_p:
        enum_outputs = vtbl_fn(self.dev.adapter, 7, ctypes.c_long, wt.UINT, ctypes.POINTER(ctypes.c_void_p))
        i = 0
        while True:
            out = ctypes.c_void_p()
            hr = enum_outputs(self.dev.adapter, i, ctypes.byref(out))
            if hr < 0:
                break
            desc = DXGI_OUTPUT_DESC()
            hr_d = vtbl_fn(out, 7, ctypes.c_long, ctypes.POINTER(DXGI_OUTPUT_DESC))(out, ctypes.byref(desc))
            if hr_d >= 0:
                r = desc.DesktopCoordinates
                # A rotated screen is duplicated unrotated, so there we draw light only.
                if desc.Rotation in (0, 1) and r.left == self.mon_x and r.top == self.mon_y and (r.right - r.left) == self.mon_w and (r.bottom - r.top) == self.mon_h:
                    try:
                        out1 = qi(out, IID_IDXGIOutput1)
                        release(out)
                        return out1
                    except OSError:
                        pass
            release(out)
            i += 1
        return ctypes.c_void_p()

    def _create_dupl(self) -> bool:
        import time
        release(self.dupl)
        if not self._output1.value:
            return False
        hr = vtbl_fn(
            self._output1, 22, ctypes.c_long,
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        )(self._output1, self.dev.device, ctypes.byref(self.dupl))
        if hr < 0:
            self.dupl.value = None
            self._last_retry = time.monotonic()
            return False
        self._acquire_fn = vtbl_fn(
            self.dupl, 8, ctypes.c_long,
            wt.UINT, ctypes.POINTER(DXGI_OUTDUPL_FRAME_INFO), ctypes.POINTER(ctypes.c_void_p),
        )
        self._release_frame_fn = vtbl_fn(self.dupl, 14, ctypes.c_long)
        if not self.tex.value:
            self.tex = self.dev.create_texture2d(self.mon_w, self.mon_h, DXGI_FORMAT_B8G8R8A8_UNORM)
            self.srv = self.dev.create_srv(self.tex)
        return True

    def poll(self, timeout_ms: int = 0) -> bool:
        """Returns True if new desktop image pixels arrived (not mouse-only)."""
        import time
        if self.unavailable:
            return False
        if not self.dupl.value:
            if time.monotonic() - self._last_retry < 0.5:
                return False
            if not self._create_dupl():
                return False

        info = DXGI_OUTDUPL_FRAME_INFO()
        res = ctypes.c_void_p()
        hr = self._acquire_fn(self.dupl, timeout_ms, ctypes.byref(info), ctypes.byref(res))
        u_hr = hr & 0xFFFFFFFF
        if u_hr == DXGI_ERROR_WAIT_TIMEOUT:
            return False
        if u_hr == DXGI_ERROR_ACCESS_LOST:
            release(self.dupl)
            self.has_frame = False
            return False
        if hr < 0:
            release(self.dupl)
            self.has_frame = False
            return False

        changed = False
        try:
            # Mouse-only updates leave LastPresentTime == 0 and AccumulatedFrames == 0
            if info.LastPresentTime != 0 or info.AccumulatedFrames > 0 or not self.has_frame:
                if res.value:
                    src_tex = qi(res, IID_ID3D11Texture2D)
                    try:
                        self.dev.ctx_copy_res(self.dev.context, self.tex, src_tex)
                        self.has_frame = True
                        changed = True
                    finally:
                        release(src_tex)
        finally:
            release(res)
            if self.dupl.value:
                self._release_frame_fn(self.dupl)
        return changed

    def suspend(self) -> None:
        """Stop duplicating the desktop; the next poll() starts again with a fresh picture."""
        release(self.dupl)
        self.has_frame = False

    @property
    def active_srv(self) -> ctypes.c_void_p | None:
        return self.srv if (self.has_frame and self.srv.value) else None

    def close(self) -> None:
        release(self.srv)
        release(self.tex)
        release(self.dupl)
        release(self._output1)


class MonitorWindow:
    """One click-through, non-activating DComp overlay window + swap chain."""

    def __init__(
        self, dev: Device, x: int, y: int, width: int, height: int,
        *, hidden_from_capture: bool = True,
    ) -> None:
        self.dev = dev
        self.x = x
        self.y = y
        self.width = width
        self.height = height
        self.hwnd = None
        self.visible = False
        self.target = ctypes.c_void_p()
        self.visual = ctypes.c_void_p()
        self.swap_chain = ctypes.c_void_p()
        self.swap_chain2 = ctypes.c_void_p()
        self.waitable = None
        self.back_tex = ctypes.c_void_p()
        self.rtv = ctypes.c_void_p()
        self._class_acquired = False

        try:
            hinst = _acquire_window_class()
            self._class_acquired = True
            ex_style = (
                WS_EX_NOREDIRECTIONBITMAP
                | WS_EX_LAYERED
                | WS_EX_TRANSPARENT
                | WS_EX_TOPMOST
                | WS_EX_TOOLWINDOW
                | WS_EX_NOACTIVATE
            )
            self.hwnd = user32.CreateWindowExW(
                ex_style, _CLASS_NAME, "Wake", WS_POPUP,
                x, y, width, height, None, None, hinst, None,
            )
            if not self.hwnd:
                raise OSError(f"CreateWindowExW failed: {ctypes.get_last_error()}")
            if hidden_from_capture and not user32.SetWindowDisplayAffinity(self.hwnd, WDA_EXCLUDEFROMCAPTURE):
                # Otherwise Wake would show up in screenshots and refract its own output.
                raise OSError(f"SetWindowDisplayAffinity failed: {ctypes.get_last_error()}")

            check_hr(
                vtbl_fn(dev.dcomp, 6, ctypes.c_long, wt.HWND, wt.BOOL, ctypes.POINTER(ctypes.c_void_p))(
                    dev.dcomp, self.hwnd, True, ctypes.byref(self.target)
                ),
                "CreateTargetForHwnd",
            )
            check_hr(
                vtbl_fn(dev.dcomp, 7, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(
                    dev.dcomp, ctypes.byref(self.visual)
                ),
                "CreateVisual",
            )
            sc_desc = DXGI_SWAP_CHAIN_DESC1(
                width, height, DXGI_FORMAT_B8G8R8A8_UNORM, False, DXGI_SAMPLE_DESC(1, 0),
                DXGI_USAGE_RENDER_TARGET_OUTPUT, 2, DXGI_SCALING_STRETCH,
                DXGI_SWAP_EFFECT_FLIP_SEQUENTIAL, DXGI_ALPHA_MODE_PREMULTIPLIED,
                DXGI_SWAP_CHAIN_FLAG_FRAME_LATENCY_WAITABLE_OBJECT,
            )
            check_hr(
                vtbl_fn(
                    dev.factory, 24, ctypes.c_long,
                    ctypes.c_void_p, ctypes.POINTER(DXGI_SWAP_CHAIN_DESC1),
                    ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                )(dev.factory, dev.device, ctypes.byref(sc_desc), None, ctypes.byref(self.swap_chain)),
                "CreateSwapChainForComposition",
            )
            self.swap_chain2 = qi(self.swap_chain, IID_IDXGISwapChain2)
            # IDXGISwapChain2: SetMaximumFrameLatency=31, GetFrameLatencyWaitableObject=33
            check_hr(vtbl_fn(self.swap_chain2, 31, ctypes.c_long, wt.UINT)(self.swap_chain2, 1), "SetMaximumFrameLatency")
            self.waitable = vtbl_fn(self.swap_chain2, 33, wt.HANDLE)(self.swap_chain2)
            if not self.waitable:
                raise OSError("GetFrameLatencyWaitableObject returned NULL")

            check_hr(vtbl_fn(self.visual, 15, ctypes.c_long, ctypes.c_void_p)(self.visual, self.swap_chain), "SetContent")
            check_hr(vtbl_fn(self.target, 3, ctypes.c_long, ctypes.c_void_p)(self.target, self.visual), "SetRoot")
            check_hr(vtbl_fn(dev.dcomp, 3, ctypes.c_long)(dev.dcomp), "DComp::Commit")

            check_hr(
                vtbl_fn(
                    self.swap_chain, 9, ctypes.c_long,
                    wt.UINT, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
                )(self.swap_chain, 0, ctypes.byref(IID_ID3D11Texture2D), ctypes.byref(self.back_tex)),
                "GetBuffer(0)",
            )
            self.rtv = dev.create_rtv(self.back_tex)
            self._present_fn = vtbl_fn(self.swap_chain, 8, ctypes.c_long, wt.UINT, wt.UINT)
            self._commit_fn = vtbl_fn(dev.dcomp, 3, ctypes.c_long)
        except Exception:
            self.close()
            raise

    def show(self) -> None:
        if not self.visible and self.hwnd:
            user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
            self.visible = True

    def hide(self) -> None:
        if self.visible and self.hwnd:
            user32.ShowWindow(self.hwnd, SW_HIDE)
            self.visible = False

    def present(self) -> None:
        check_hr(self._present_fn(self.swap_chain, 1, 0), "Present")
        self._commit_fn(self.dev.dcomp)
        # FLIP_SEQUENTIAL rotates back buffers; refresh RTV for the new buffer 0
        release(self.rtv)
        release(self.back_tex)
        check_hr(
            vtbl_fn(
                self.swap_chain, 9, ctypes.c_long,
                wt.UINT, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
            )(self.swap_chain, 0, ctypes.byref(IID_ID3D11Texture2D), ctypes.byref(self.back_tex)),
            "GetBuffer(0)",
        )
        self.rtv = self.dev.create_rtv(self.back_tex)

    def wait_for_vsync(self, timeout_ms: int = 50) -> None:
        if self.waitable:
            kernel32.WaitForSingleObject(self.waitable, timeout_ms)

    def close(self) -> None:
        release(self.rtv)
        release(self.back_tex)
        if self.waitable:
            kernel32.CloseHandle(self.waitable)
            self.waitable = None
        release(self.swap_chain2)
        release(self.swap_chain)
        release(self.visual)
        release(self.target)
        if self.hwnd:
            user32.DestroyWindow(self.hwnd)
            self.hwnd = None
        if self._class_acquired:
            _release_window_class()
            self._class_acquired = False
