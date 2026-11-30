"""CUDA perspective resampling with the pinned OpenCV renderer as its reference."""
from collections import OrderedDict
from time import perf_counter


KERNEL = r"""
__device__ void cubic_weights(float t, float* w) {
    float t2 = t*t, s = 1-t;
    w[0] = -0.75f*t*(s*s);
    w[1] = fmaf(t2, fmaf(1.25f, t, -2.25f), 1.f);
    w[3] = -0.75f*t2*s;
    w[2] = 1.f - w[0] - w[1] - w[3];
}

__device__ void cubic_pixel(const unsigned char* src, unsigned char* dst, const double* m,
    int sw, int sh, int x, int y, int red, int green, int blue) {
    // OpenCV 5 evaluates cubic at a continuous coordinate using float matrix coefficients.
    float row_x = (float)m[1]*y + (float)m[2];
    float row_y = (float)m[4]*y + (float)m[5];
    float row_z = (float)m[7]*y + (float)m[8];
    double denominator = row_z + (double)(float)m[6]*x;
    float sx = denominator != 0 ? (row_x + (double)(float)m[0]*x) / denominator : -1.e9;
    float sy = denominator != 0 ? (row_y + (double)(float)m[3]*x) / denominator : -1.e9;
    if (sx <= -2 || sx >= sw+1 || sy <= -2 || sy >= sh+1) {
        dst[0] = red; dst[1] = green; dst[2] = blue;
        return;
    }
    int ix = __float2int_rd(sx), iy = __float2int_rd(sy);
    float wx[4], wy[4];
    cubic_weights(sx-ix, wx);
    cubic_weights(sy-iy, wy);
    float r = 0, g = 0, b = 0;
    for (int i = 0; i < 4; i++) {
        int py = iy + i - 1;
        float lr = 0, lg = 0, lb = 0;
        for (int j = 0; j < 4; j++) {
            int px = ix + j - 1;
            if (px >= 0 && px < sw && py >= 0 && py < sh) {
                const unsigned char* rgb = src + (py*sw + px)*3;
                lr = fmaf(rgb[0], wx[j], lr);
                lg = fmaf(rgb[1], wx[j], lg);
                lb = fmaf(rgb[2], wx[j], lb);
            } else {
                lr = fmaf(red, wx[j], lr);
                lg = fmaf(green, wx[j], lg);
                lb = fmaf(blue, wx[j], lb);
            }
        }
        r = fmaf(lr, wy[i], r);
        g = fmaf(lg, wy[i], g);
        b = fmaf(lb, wy[i], b);
    }
    dst[0] = min(255, max(0, __float2int_rn(r)));
    dst[1] = min(255, max(0, __float2int_rn(g)));
    dst[2] = min(255, max(0, __float2int_rn(b)));
}

extern "C" __global__ void project(const unsigned char* src, unsigned char* dst,
    const short* weights, const double* inverse, int sw, int sh, int dw, int count,
    int window, int red, int green, int blue) {
    int pixel = blockIdx.x * blockDim.x + threadIdx.x;
    if (pixel >= count) return;
    int x = pixel % dw, y = pixel / dw;
    if (window == 0) {
        cubic_pixel(src, dst + 3*pixel, inverse, sw, sh, x, y, red, green, blue);
        return;
    }
    double z = inverse[6]*x + inverse[7]*y + inverse[8];
    double scale = z != 0 ? 32.0/z : 0;
    double fx = (inverse[0]*x + inverse[1]*y + inverse[2])*scale;
    double fy = (inverse[3]*x + inverse[4]*y + inverse[5])*scale;
    int qx = __double2int_rn(fmin(2147483647.0, fmax(-2147483648.0, fx)));
    int qy = __double2int_rn(fmin(2147483647.0, fmax(-2147483648.0, fy)));
    int taps = window*window, first_x = (qx >> 5) - (window/2-1);
    int first_y = (qy >> 5) - (window/2-1);
    const short* table = weights + ((qy & 31)*32 + (qx & 31))*taps;
    int r = 16384, g = 16384, b = 16384;
    for (int row = 0; row < window; row++) {
        int sy = first_y + row;
        for (int column = 0; column < window; column++) {
            int sx = first_x + column, weight = table[row*window + column];
            if (sx >= 0 && sx < sw && sy >= 0 && sy < sh) {
                const unsigned char* rgb = src + (sy*sw + sx)*3;
                r += rgb[0]*weight; g += rgb[1]*weight; b += rgb[2]*weight;
            } else {
                r += red*weight; g += green*weight; b += blue*weight;
            }
        }
    }
    dst[3*pixel] = min(255, max(0, r >> 15));
    dst[3*pixel+1] = min(255, max(0, g >> 15));
    dst[3*pixel+2] = min(255, max(0, b >> 15));
}
"""


def interpolation_table(cv, np, method, window):
    """Read the coefficients from OpenCV with an impulse at every kernel position."""
    fractions = np.arange(32, dtype=np.float32)/32
    x, y = np.meshgrid(fractions+window, fractions+window)
    table = np.empty((32, 32, window, window), dtype=np.int16)
    impulse = np.zeros((window*3, window*3), dtype=np.float32)
    offset = window//2-1
    for row in range(window):
        for column in range(window):
            impulse[window-offset+row, window-offset+column] = 1
            weights = cv.remap(impulse, x, y, method)
            table[:, :, row, column] = np.clip(np.rint(weights*32768), -32768, 32767)
            impulse[window-offset+row, window-offset+column] = 0
    middle = window//2
    for tap in table.reshape(1024, window, window):
        remainder = 32768 - int(tap.sum())
        if remainder:
            candidates = tap[middle:middle+2, middle:middle+2]
            index = candidates.argmax() if remainder>0 else candidates.argmin()
            row, column = np.unravel_index(index, candidates.shape)
            candidates[row, column] += remainder
    return table


class CudaCamera:
    def __init__(self):
        import cupy as cp
        import cv2
        import numpy as np

        self.cp, self.cv, self.np = cp, cv2, np
        self.kernel = cp.RawKernel(KERNEL, "project", options=("--fmad=false",))
        self.pages = OrderedDict()
        self.tables = {}
        self.continuous_cubic = int(cv2.__version__.split(".")[0])>=5
        self.output = None

    def __getattr__(self, name):
        return getattr(self.cv, name)

    def warpPerspective(self, image, matrix, size, *, flags, borderMode, borderValue):
        if flags not in (self.cv.INTER_CUBIC, self.cv.INTER_LANCZOS4) or borderMode!=self.cv.BORDER_CONSTANT:
            return self.cv.warpPerspective(image, matrix, size, flags=flags, borderMode=borderMode, borderValue=borderValue)
        try:
            return self.project(image, matrix, size, flags, borderValue)
        except Exception as error:
            raise RuntimeError(f"CUDA projection failed ({type(error).__name__})") from error

    def project(self, image, matrix, size, flags, borderValue):
        cp, cv, np = self.cp, self.cv, self.np
        window = 4 if flags==cv.INTER_CUBIC else 8
        if window==4 and self.continuous_cubic:
            window = 0
        if flags not in self.tables:
            self.tables[flags] = (cp.asarray(interpolation_table(cv, np, flags, window))
                                  if window else cp.empty(1, dtype=cp.int16))
        address = id(image)
        if address not in self.pages:
            self.pages[address] = (image, cp.asarray(image))
            if len(self.pages)>2:
                self.pages.popitem(last=False)
        self.pages.move_to_end(address)
        width, height = size
        if self.output is None or self.output.shape!=(height, width, 3):
            self.output = cp.empty((height, width, 3), dtype=cp.uint8)
        count = width*height
        inverse = cp.asarray(cv.invert(matrix)[1])
        integers = tuple(map(np.int32, (image.shape[1], image.shape[0], width, count, window, *borderValue)))
        self.kernel(((count+255)//256,), (256,),
                    (self.pages[address][1], self.output, self.tables[flags], inverse, *integers))
        return self.output.get()


def rounding_difference(expected, actual):
    import numpy as np

    differing = np.count_nonzero(expected!=actual)/expected.size
    maximum = int(np.abs(expected.astype(np.int16)-actual).max()) if differing else 0
    return maximum, differing


def verify_camera(renderer, plan):
    """Warm CUDA, then check pixels and end-to-end frame time on the accepted shot plan."""
    cpu = renderer.Frames(plan)
    gpu = renderer.Frames(plan)
    camera = CudaCamera()
    gpu.cv = camera
    duration = plan["duration"]
    positions = {duration*fraction for fraction in (0.05, 0.19, 0.37, 0.53, 0.71, 0.89)}
    moving = next((shot for shot in plan["shots"] if shot["moves"]), None)
    if moving:
        move = moving["moves"][0]
        positions.add(moving["start"] + move["at"] + move["duration"]/2)
    if len(plan["shots"])>1:
        first = plan["shots"][0]
        transition = min(plan["config"]["transition_seconds"], first["duration"]/5)
        if transition>0:
            positions.add(first["end"]-transition/2)
    gpu.frame(min(positions))
    cpu_seconds = gpu_seconds = 0
    shade_mismatch = 0
    maximum_delta = 0
    for position in sorted(positions):
        start = perf_counter()
        expected = cpu.frame(position)
        middle = perf_counter()
        actual = gpu.frame(position)
        cpu_seconds += middle-start
        gpu_seconds += perf_counter()-middle
        # Allow only rare rounding differences of one 8-bit shade between processors.
        delta, differing = rounding_difference(expected, actual)
        shade_mismatch = max(shade_mismatch, differing)
        maximum_delta = max(maximum_delta, delta)
        if delta>1 or differing>0.001:
            return None, {"passed": False, "reason": "Sample differed from OpenCV CPU beyond rounding tolerance",
                          "max_delta": maximum_delta, "mismatch_ratio": shade_mismatch}
    passed = gpu_seconds < cpu_seconds
    metrics = {"passed": passed, "frames": len(positions), "cpu_seconds": round(cpu_seconds, 4),
               "gpu_seconds": round(gpu_seconds, 4), "max_delta": maximum_delta,
               "mismatch_ratio": shade_mismatch}
    return (camera if passed else None), metrics
