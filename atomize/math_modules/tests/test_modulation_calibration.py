import numpy as np
import pytest

pytest.importorskip('scipy')

from atomize.math_modules.modulation_calibration import calibrate, modulated_line, remaining_angle

FIELD = np.round(3390 + 0.1*np.arange(201), 3)


def record(gain, width, voltages, snr=100, angle=35., center=3400.4, seed=0, field=FIELD):
    """X + iY with different offsets and slopes, scaled to a lock-in range of mV."""
    lines = np.array([modulated_line(field, center, width, gain*v) for v in voltages])
    noise = np.random.default_rng(seed).standard_normal((2, *lines.shape))
    lines = lines/np.abs(lines).max()
    drift = np.outer(np.arange(len(voltages)), 0.02*(field - field[0])) + 0.3 - 0.2j
    return 0.004*(lines*np.exp(1j*np.radians(angle)) + (noise[0] + 1j*noise[1])/snr + drift)


@pytest.mark.parametrize('modulation', [0.01, 0.5, 3, 20])
def test_line_agrees_with_direct_integration(modulation):
    theta = (np.arange(4000) + 0.5)*np.pi/4000
    gamma = 0.7*3**0.5/2
    shifted = (FIELD - 3400.4)[:, None] + modulation/2*np.cos(theta)
    direct = 2*np.mean(gamma/(shifted**2 + gamma**2)*np.cos(theta), axis=1)
    line = modulated_line(FIELD, 3400.4, 0.7, modulation)
    np.testing.assert_allclose(line, direct, atol=1e-6*np.abs(direct).max())
    assert line[np.argmax(np.abs(FIELD - 3400.4) < 0.45)] > 0


def test_weak_modulation_gives_the_width_of_the_derivative():
    field = np.linspace(-3, 3, 60001)
    line = modulated_line(field, 0, 0.7, 0.001)
    assert field[np.argmin(line)] - field[np.argmax(line)] == pytest.approx(0.7, abs=1e-3)


@pytest.mark.parametrize('gain, width, top', [(0.675, 0.7, 5), (0.675, 0.7, 2), (3, 0.7, 2), (0.675, 1.8, 5), (12, 0.5, 0.5)])
@pytest.mark.parametrize('angle', [0, 35, 140, -100, 180])
def test_gain_width_and_phase_are_recovered(gain, width, top, angle):
    voltages = np.linspace(0.1*top, top, 5)
    result = calibrate(FIELD, voltages, record(gain, width, voltages, angle=angle))
    assert result['gain'] == pytest.approx(gain, rel=0.03)
    assert abs(result['gain'] - gain) < 5*result['gain_error']
    assert result['width'] == pytest.approx(width, rel=0.03)
    assert np.cos(np.radians(result['angle'] - angle)) == pytest.approx(1, abs=1e-4)
    assert not result['warnings']


def test_error_estimate_is_realistic():
    voltages = np.linspace(0.2, 2, 5)
    results = [calibrate(FIELD, voltages, record(0.675, 0.7, voltages, snr=30, seed=k)) for k in range(20)]
    spread = np.std([r['gain'] for r in results])
    assert 0.5 < spread/np.mean([r['gain_error'] for r in results]) < 2


def test_falling_field_and_order_of_voltages_do_not_matter():
    voltages = np.linspace(0.5, 5, 5)
    data = record(0.675, 0.7, voltages)
    assert calibrate(FIELD[::-1], voltages[::-1], data[::-1, ::-1])['gain'] == pytest.approx(
        calibrate(FIELD, voltages, data)['gain'], rel=1e-3)


def test_remaining_angle_after_the_correction():
    voltages = np.linspace(0.5, 5, 5)
    result = calibrate(FIELD, voltages, record(0.675, 0.7, voltages, angle=35))
    good = record(0.675, 0.7, [5], angle=35 - result['angle'], seed=5)[0]
    wrong = record(0.675, 0.7, [5], angle=35 + result['angle'], seed=5)[0]
    assert abs(remaining_angle(FIELD, 5, good, result)) < 1
    assert remaining_angle(FIELD, 5, wrong, result) == pytest.approx(70, abs=1)


def warning(text, *args, **kwargs):
    voltages = kwargs.pop('voltages', np.linspace(0.2, 2, 5))
    field = kwargs.get('field', FIELD)
    data = record(*args, voltages, **kwargs)
    return any(text in item for item in calibrate(field, voltages, data)['warnings'])


def test_poor_conditions_are_reported():
    assert warning('known only', 0.3, 1.8, snr=20)
    assert warning('much weaker', 0.3, 1.8, snr=1000)
    assert warning('field step', 3, 0.7, field=np.arange(3380, 3420, 0.5))
    assert warning('edge', 0.675, 0.7, center=3391.)


def test_second_line_is_reported():
    voltages = np.linspace(0.5, 5, 5)
    one, other = (record(0.675, 0.7, voltages, center=center) for center in (3400.4, 3403.5))
    assert any('does not describe' in item for item in calibrate(FIELD, voltages, one + 0.2*other)['warnings'])
    with pytest.raises(ValueError, match='one narrow line'):
        calibrate(FIELD, voltages, one + other)


@pytest.mark.parametrize('signals', [np.zeros((5, 201), complex), record(1, 0.7, [1.]*5, snr=0.05)])
def test_no_line_is_an_error(signals):
    with pytest.raises(ValueError, match='No line'):
        calibrate(FIELD, np.linspace(0.2, 2, 5), signals)
