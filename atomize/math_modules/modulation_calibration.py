"""Lock-in phase and field modulation of a CW EPR resonator from one narrow line.

The line is recorded at several modulation voltages with both lock-in channels.
A strong modulation broadens the first harmonic in a known way, so one fit of
all spectra gives the modulation in G per V together with the true line width.
"""

import numpy as np

SQRT3 = 3**0.5


def modulated_line(field, center, width, modulation):
    """First harmonic of a Lorentzian line recorded with field modulation.

    ``width`` is the peak-to-peak width of the undistorted derivative and
    ``modulation`` the peak-to-peak modulation, in the units of ``field``. The
    low-field lobe is positive. Exact for any modulation: the average of
    cos / (z + a cos) over a period has a closed form.
    """
    z = np.asarray(field, dtype=float) - center + 0.5j*SQRT3*width
    a = 0.5*modulation
    return -2*np.imag(1 - z/(np.sqrt(z - a)*np.sqrt(z + a)))/a


def _noise(signals):
    """Point-to-point noise of one channel; slow signals do not count."""
    step = np.diff(signals, 4, axis=-1)
    return 1.4826*float(np.median(np.abs(np.concatenate((step.real, step.imag), axis=None))))/70**0.5


def _without_baseline(field, signals):
    """Remove a constant and a slope from every spectrum."""
    basis = np.linalg.qr(np.c_[np.ones(len(field)), field - field.mean()])[0]
    return signals - (signals @ basis) @ basis.T


def _model(field, voltages, center, width, gain):
    lines = [modulated_line(field, center, width, gain*v) for v in voltages]
    return _without_baseline(field, np.array(lines))


def calibrate(field, voltages, signals):
    """Fit X + iY spectra (one row per voltage) of one line.

    Returns a dict: ``gain`` (G per V) with ``gain_error``, ``width`` and
    ``center`` of the line, ``angle`` with ``angle_error`` (deg; add it to the
    lock-in phase to have the whole signal in X, low-field lobe positive),
    ``data`` and ``fit`` (baseline-free spectra turned to this phase) and
    ``warnings``. Raises ValueError if there is no single line to fit.
    """
    from scipy.optimize import least_squares

    field = np.asarray(field, dtype=float)
    voltages = np.asarray(voltages, dtype=float)
    signals = np.asarray(signals)
    if len(field) < 20:
        raise ValueError('Too few field points: decrease the field step.')
    noise = _noise(signals)
    data = _without_baseline(field, signals)
    top = float(np.abs(data).max())
    if top == 0 or top < 6*noise:
        raise ValueError('No line is found: check the field range, the sample and the sensitivity.')
    data = data/top
    noise = noise/top

    strongest = data[np.argmax(voltages)]
    angle = 0.5*np.angle(np.sum(strongest**2))
    turned = np.convolve((strongest*np.exp(-1j*angle)).real, np.ones(3)/3, 'same')[1:-1]
    first, second = sorted((field[1:-1][np.argmax(turned)], field[1:-1][np.argmin(turned)]))
    center, distance = (first + second)/2, max(second - first, abs(field[1] - field[0]))

    def residuals(p, amplitude=False):
        model = _model(field, voltages, p[0], np.exp(p[1]), np.exp(p[2]))
        scale = np.sum(model*data)/np.sum(model**2)
        if amplitude:
            return scale, model
        rest = data - scale*model
        return np.concatenate((rest.real, rest.imag), axis=None)

    parts = (0.1, 0.2, 0.4, 0.7, 1.0)
    starts = [(center, np.log(w*distance), np.log(m*distance/voltages.max())) for w in parts for m in parts]
    starts.sort(key=lambda p: np.sum(residuals(p)**2))
    best = min((least_squares(residuals, p, x_scale=(0.1*distance, 0.1, 0.1)) for p in starts[:3]),
               key=lambda found: found.cost)

    center = float(best.x[0])
    width, gain = (float(v) for v in np.exp(best.x[1:]))
    scale, model = residuals(best.x, amplitude=True)
    spread = (2*best.cost/(len(best.fun) - 5 - 4*len(voltages)))**0.5
    try:
        gain_error = gain*spread*float(np.linalg.inv(best.jac.T @ best.jac)[2, 2])**0.5
    except np.linalg.LinAlgError:
        gain_error = np.inf
    if not field.min() < center < field.max() or np.abs(scale*model).max() < 6*spread:
        raise ValueError('The spectra do not look like one narrow line: check the sample and the field range.')

    modulation = gain*voltages.max()
    warnings = []
    if gain_error > 0.03*gain:
        warnings.append(f'G per V is known only to {100*gain_error/gain:.0f} %. Use a narrower line, '
                        'a stronger modulation or more scans.')
    if modulation < 0.7*width:
        warnings.append('The strongest modulation is much weaker than the line width: the result depends '
                        'on small changes of the line shape.')
    if np.abs(np.diff(field)).max() > 0.3*width:
        warnings.append('The field step is too large for this line.')
    if min(center - field.min(), field.max() - center) < 2*width + modulation:
        warnings.append('The line is too close to the edge of the field range.')
    if spread > 3*noise and spread > 0.02:
        warnings.append('The fit does not describe the spectra well. Possible reasons: a line that is not a single '
                        'Lorentzian, microwave saturation, or a modulation that does not follow the voltage.')

    turn = np.exp(-1j*np.angle(scale))
    return {'gain': gain, 'gain_error': gain_error, 'width': width, 'center': center,
            'angle': float(np.degrees(np.angle(scale))),
            'angle_error': float(np.degrees(spread/(abs(scale)*np.sum(model**2)**0.5))),
            'data': data*turn*top, 'fit': (scale*turn).real*model*top, 'warnings': warnings}


def remaining_angle(field, voltage, signal, result):
    """Phase error (deg) left in a spectrum recorded after the calibration."""
    data = _without_baseline(np.asarray(field, dtype=float), np.asarray(signal)[None])
    model = _model(np.asarray(field, dtype=float), [voltage], result['center'], result['width'], result['gain'])
    return float(np.degrees(np.angle(np.sum(model*data))))
