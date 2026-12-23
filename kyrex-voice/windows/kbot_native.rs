//! Pure computation only. The worker owns capture, consent and all input.
#[no_mangle]
pub unsafe extern "C" fn glide_v2(x: i32, y: i32, u: i32, v: i32, n: usize, out: *mut i32) -> bool {
    if !(1..=36).contains(&n) || out.is_null() {
        return false;
    }
    // Caller supplies two writable i32s per step.
    for (i, p) in std::slice::from_raw_parts_mut(out, 2 * n)
        .chunks_exact_mut(2)
        .enumerate()
    {
        let t = (i + 1) as f64 / n as f64;
        // Minimum-jerk trajectory with zero endpoint velocity and acceleration.
        let f = t * t * t * (10. + t * (6. * t - 15.));
        let at = |a: i32, b: i32| (a as f64 + (b as f64 - a as f64) * f).round_ties_even() as i32;
        p[0] = at(x, u);
        p[1] = at(y, v);
    }
    true
}

// Caller holds distinct contiguous buffers of the declared lengths for this call.
#[no_mangle]
pub unsafe extern "C" fn rgb_v1(
    src: *const u8,
    len: usize,
    pitch: usize,
    step: usize,
    w: usize,
    h: usize,
    dst: *mut u8,
    count: usize,
) -> bool {
    if src.is_null()
        || dst.is_null()
        || [len, pitch, step, w, h, count]
            .iter()
            .any(|&n| n == 0 || n > isize::MAX as usize)
    {
        return false;
    }
    let Some(row) = step.checked_mul(w - 1).and_then(|a| a.checked_add(3)) else {
        return false;
    };
    if step < 3
        || row > pitch
        || (h - 1)
            .checked_mul(pitch)
            .and_then(|a| a.checked_add(row))
            .is_none_or(|end| end > len)
        || w.checked_mul(h).and_then(|a| a.checked_mul(3)) != Some(count)
    {
        return false;
    }
    let input = std::slice::from_raw_parts(src, len);
    let output = std::slice::from_raw_parts_mut(dst, count);
    for (line, buf) in input.chunks(pitch).zip(output.chunks_exact_mut(w * 3)) {
        for (pixel, rgb) in line.chunks(step).zip(buf.chunks_exact_mut(3)) {
            rgb.copy_from_slice(&[pixel[2], pixel[1], pixel[0]]);
        }
    }
    true
}
