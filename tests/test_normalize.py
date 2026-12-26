import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np
import pytest
from PyQt6.QtCore import QObject, QPoint, Qt
from PyQt6.QtWidgets import QApplication

from atomize.main import widgets
from atomize.main.widgets import CrosshairDock, curve_levels, match_curve
from test_liveplot_runs import liveplot
from test_plot_actions import area, mouse, place, show

T = np.linspace(0, 10, 501)


def noise(size, seed=1, n=len(T)):
    return size * np.random.default_rng(seed).standard_normal(n)


def echo(height=1.0, center=4.0, width=0.6):
    return height * np.exp(-((T - center) / width)**2)


def decay(height=1.0, time=2.0):
    return height * np.exp(-T / time)


@pytest.fixture
def dock(area):
    return show(area, CrosshairDock(name='Test'))


def live(dock, name, i, q, x=T):
    """A live frame with both quadratures, as the main window passes it."""
    data = np.array(((x, x), (i, q)))
    dock.plot(data[0], data[1], parametric=True, name=name, scatter='False', vline='False')
    QApplication.processEvents()


def single(dock, name, y, x=T):
    dock.plot(x, y, parametric=True, name=name, scatter='False')
    QApplication.processEvents()


def scale(dock, name):
    return dock.curves[name].transform().m22()


def drawn(dock, name):
    curve = dock.curves[name]
    return curve.yData * curve.transform().m22() + curve.y()


def text(dock, name):
    return dock.legend.getLabel(dock.curves[name]).text


def press(dock):
    dock.normalize_button.click()
    QApplication.processEvents()


# ----- calculation -----

def test_levels_ignore_spikes_and_noise_but_keep_peaks():
    y = 5 * echo() + 2
    assert curve_levels(y) == pytest.approx((2, 7), abs=1e-3)
    spiked = y.copy()
    spiked[300], spiked[50] = 100, -100
    assert curve_levels(spiked) == pytest.approx((2, 7), abs=1e-3)
    heights = [np.subtract(*curve_levels(y + noise(0.25, seed))[::-1]) for seed in range(30)]
    assert np.mean(heights) == pytest.approx(5, rel=0.12)
    assert np.mean([np.ptp(y + noise(0.25, seed)) for seed in range(30)]) > np.mean(heights)


@pytest.mark.parametrize('points_per_period', [4, 5, 6, 8, 10, 14, 25])
def test_levels_keep_fast_oscillations(points_per_period):
    y = 3 * np.cos(2 * np.pi * np.arange(1000) / points_per_period + 0.3)
    assert np.subtract(*curve_levels(y)[::-1]) == pytest.approx(np.ptp(y), rel=0.06)


def test_levels_keep_short_and_edge_data():
    assert curve_levels(np.array([1., 5., 2.])) == (1, 5)
    y = decay(4)
    assert curve_levels(y)[1] == pytest.approx(4)


@pytest.mark.parametrize('own, other', [(0.2, 0), (0, 0.2), (0.2, 0.2), (0.2, 0.05), (0, 0)])
def test_match_is_not_biased_by_noise(own, other):
    found = [match_curve(T, 100 * (echo() + noise(own, 2 * k)) + 7, T, echo() + noise(other, 2 * k + 1))
             for k in range(40)]
    assert None not in found
    assert np.mean([a for a, _ in found]) == pytest.approx(0.01, rel=0.04)


def test_match_handles_other_grids_directions_and_spikes():
    x = np.linspace(8, 1, 173)
    y = 40 * np.exp(-((x - 4) / 0.6)**2) - 3
    y[20] = 5000
    a, b = match_curve(x, y, T, echo())
    assert (a, b) == (pytest.approx(1 / 40, rel=0.01), pytest.approx(3 / 40, abs=0.01))
    assert match_curve(T, echo(), T + 20, echo()) is None
    assert match_curve(T, -echo(), T, echo()) is None
    assert match_curve(T, noise(1), T, echo()) is None


# ----- I/Q pairs -----

@pytest.mark.parametrize('swapped', [False, True])
@pytest.mark.parametrize('sign', [1, -1])
def test_live_pair_has_one_scale_and_q_stays_small(dock, swapped, sign):
    i, q = sign * echo(200) + 10, 0.02 * echo(200) + noise(0.5) + 3
    names = ('ch_1', 'ch') if swapped else ('ch', 'ch_1')
    live(dock, 'ch', *((q, i) if swapped else (i, q)))
    press(dock)
    main, weak = names
    assert curve_levels(drawn(dock, main)) == pytest.approx((0, 1), abs=0.01)
    assert scale(dock, main) == scale(dock, weak) == pytest.approx(1 / 200, rel=0.02)
    assert dock.curves[weak].y() == 0
    assert np.ptp(drawn(dock, weak)) < 0.05
    np.testing.assert_array_equal(dock.get_raw_data(main)[1], i)
    np.testing.assert_array_equal(dock.get_raw_data(weak)[1], q)


def test_large_offset_of_q_does_not_make_it_the_main_curve(dock):
    live(dock, 'ch', echo(10), np.full(len(T), 5000.) + noise(0.1))
    press(dock)
    assert scale(dock, 'ch') == scale(dock, 'ch_1') == pytest.approx(0.1, rel=0.02)


def test_pair_ratio_is_kept_with_a_wrong_phase(dock):
    phase = np.radians(35)
    live(dock, 'ch', echo(50) * np.cos(phase), echo(50) * np.sin(phase))
    press(dock)
    assert np.ptp(drawn(dock, 'ch_1')) / np.ptp(drawn(dock, 'ch')) == pytest.approx(np.tan(phase), rel=1e-6)


@pytest.mark.parametrize('active', ['a', 'a_1'])
def test_two_pairs_match_the_i_curves(dock, active):
    live(dock, 'a', echo(2) + 1, noise(0.02))
    live(dock, 'b', echo(500) + 40 + noise(5, 2), noise(5, 3) + 20)
    dock.activate(dock.curves[active])
    press(dock)
    assert scale(dock, 'a') == scale(dock, 'a_1') == 1
    assert scale(dock, 'b') == scale(dock, 'b_1') == pytest.approx(2 / 500, rel=0.03)
    assert dock.curves['b_1'].y() == 0
    assert drawn(dock, 'b')[:50].mean() == pytest.approx(1, abs=0.02)
    assert np.abs(drawn(dock, 'b_1')).max() < 0.4


def test_match_with_i_in_different_channels(dock):
    live(dock, 'a', echo(2), noise(0.01))
    live(dock, 'b', noise(0.1, 2), echo(20))
    dock.activate(dock.curves['a'])
    press(dock)
    assert scale(dock, 'b') == scale(dock, 'b_1') == pytest.approx(0.1, rel=0.03)


def test_pairs_and_single_curves_together(dock):
    live(dock, 'ch', echo(100), noise(0.5))
    single(dock, 'ref', echo(4))
    press(dock)
    assert scale(dock, 'ch') == scale(dock, 'ch_1') == pytest.approx(0.01, rel=0.03)
    assert scale(dock, 'ref') == pytest.approx(0.25, rel=0.01)
    dock.activate(dock.curves['ref'])
    press(dock)
    assert scale(dock, 'ch') == scale(dock, 'ch_1') == pytest.approx(4 * 0.25 / 100, rel=0.03)


def test_separate_curves_with_pair_like_names_are_not_a_pair(dock):
    single(dock, 'T1_1', echo(100))
    single(dock, 'T1_2', echo(4))
    single(dock, 'T1', echo(20))
    press(dock)
    for name in dock.curves:
        assert np.ptp(drawn(dock, name)) == pytest.approx(1, rel=0.01), name


def test_a_pair_that_becomes_a_single_curve_is_not_a_pair(dock):
    live(dock, 'ch', echo(100), noise(0.5))
    single(dock, 'ch', echo(10))
    assert not dock.pairs
    dock.clear()
    live(dock, 'ch', echo(100), noise(0.5))
    dock.clear()
    assert not dock.pairs and not dock.normalized


@pytest.mark.parametrize('hidden', ['ch', 'ch_1'])
def test_hidden_curve_of_a_pair(dock, hidden):
    live(dock, 'ch', echo(100), noise(0.5))
    dock.toggle_curve(dock.curves[hidden])
    press(dock)
    assert scale(dock, 'ch') == scale(dock, 'ch_1') == pytest.approx(0.01, rel=0.03)


def test_hidden_pair_is_left_alone(dock):
    live(dock, 'a', echo(100), noise(0.5))
    live(dock, 'b', echo(10), noise(0.05))
    for name in ('a', 'a_1'):
        dock.toggle_curve(dock.curves[name])
    press(dock)
    assert scale(dock, 'a') == scale(dock, 'a_1') == 1
    assert scale(dock, 'b') == pytest.approx(0.1, rel=0.03)


@pytest.mark.parametrize('deleted, main', [('ch', 'ch'), ('ch_1', 'ch')])
def test_deleted_live_curve_returns_with_the_scale_of_its_pair(dock, deleted, main):
    i, q = echo(100) + 20, noise(0.5)
    live(dock, 'ch', i, q)
    press(dock)
    before = {name: (scale(dock, name), dock.curves[name].y()) for name in dock.curves}
    dock.del_item(dock.curves[deleted])
    live(dock, 'ch', i, q)
    assert {name: (scale(dock, name), dock.curves[name].y()) for name in dock.curves} == before
    assert '×' in text(dock, deleted)


def test_deleted_pair_returns_as_measured(dock):
    live(dock, 'ch', echo(100), noise(0.5))
    press(dock)
    for name in ('ch', 'ch_1'):
        dock.del_item(dock.curves[name])
    live(dock, 'ch', echo(100), noise(0.5))
    assert scale(dock, 'ch') == scale(dock, 'ch_1') == 1
    assert text(dock, 'ch') == 'ch'


def test_single_curve_that_becomes_a_pair_shares_its_scale(dock):
    single(dock, 'ch', echo(100))
    press(dock)
    live(dock, 'ch', echo(100), noise(0.5))
    assert scale(dock, 'ch_1') == scale(dock, 'ch') == pytest.approx(0.01, rel=0.01)


def test_scale_is_fixed_for_new_frames_until_pressed_again(dock):
    live(dock, 'ch', echo(100), noise(0.5))
    press(dock)
    first = scale(dock, 'ch')
    live(dock, 'ch', echo(150), noise(0.5, 2))
    assert scale(dock, 'ch') == scale(dock, 'ch_1') == first
    assert np.ptp(drawn(dock, 'ch')) == pytest.approx(1.5, rel=0.02)
    press(dock)
    assert scale(dock, 'ch') == scale(dock, 'ch_1') == pytest.approx(1 / 150, rel=0.02)


@pytest.mark.parametrize('clicked', ['ch', 'ch_1'])
def test_reset_of_either_curve_resets_the_pair(dock, clicked):
    live(dock, 'ch', echo(100) + 5, noise(0.5))
    press(dock)
    assert text(dock, 'ch') == f"ch ×{scale(dock, 'ch'):.3g}"
    dock.reset_position(dock.curves[clicked])
    for name in ('ch', 'ch_1'):
        curve = dock.curves[name]
        assert (scale(dock, name), curve.x(), curve.y(), text(dock, name)) == (1, 0, 0, name)
    assert not dock.normalized


@pytest.mark.parametrize('clicked', ['ch', 'ch_1'])
def test_menu_normalizes_only_that_pair(dock, clicked):
    live(dock, 'ch', echo(100), noise(0.5))
    single(dock, 'ref', echo(4))
    dock.activate(dock.curves['ref'])
    menu = dock.curve_menu(dock.curves[clicked])
    next(a for a in menu.actions() if a.text().startswith('Normalize')).trigger()
    assert scale(dock, 'ch') == scale(dock, 'ch_1') == pytest.approx(0.01, rel=0.03)
    assert scale(dock, 'ref') == 1


def unpair(dock, name):
    """Click Unpair in the curve menu; False if the menu does not have it."""
    action = next((a for a in dock.curve_menu(dock.curves[name]).actions() if a.text().startswith('Unpair')), None)
    if action is not None:
        action.trigger()
    return action is not None


@pytest.mark.parametrize('clicked', ['T', 'T_1'])
@pytest.mark.parametrize('normalized_before', [False, True])
def test_unpaired_curves_get_their_own_scales_also_with_new_data(dock, clicked, normalized_before):
    first, second = 290 - 20 * T, 80 - 5 * T
    live(dock, 'T', first, second)
    if normalized_before:
        press(dock)
        assert scale(dock, 'T') == scale(dock, 'T_1')
    assert unpair(dock, clicked)
    for _ in range(2):
        press(dock)
        for name in ('T', 'T_1'):
            assert curve_levels(drawn(dock, name)) == pytest.approx((0, 1)), name
        live(dock, 'T', first, second)
        assert not dock.pairs and not unpair(dock, clicked)
    dock.reset_position(dock.curves['T'])
    assert scale(dock, 'T') == 1 and scale(dock, 'T_1') != 1


def test_unpaired_curve_deleted_and_drawn_again_stays_unpaired(dock):
    live(dock, 'T', 290 - 20 * T, 80 - 5 * T)
    unpair(dock, 'T')
    press(dock)
    dock.del_item(dock.curves['T_1'])
    live(dock, 'T', 290 - 20 * T, 80 - 5 * T)
    assert not dock.pairs
    assert scale(dock, 'T_1') == 1 and text(dock, 'T_1') == 'T_1'


def test_unpair_acts_on_one_pair_and_ends_when_the_plot_is_cleared(dock):
    live(dock, 'a', echo(100), noise(0.5))
    live(dock, 'b', echo(10), noise(0.05))
    unpair(dock, 'a')
    assert dock.pairs == {'b': 'b_1', 'b_1': 'b'}
    dock.clear()
    live(dock, 'a', echo(100), noise(0.5))
    assert dock.pairs == {'a': 'a_1', 'a_1': 'a'}


def test_no_unpair_for_single_curves(dock):
    single(dock, 'T1', echo(1))
    single(dock, 'T1_1', echo(2))
    assert not unpair(dock, 'T1') and not unpair(dock, 'T1_1')


def test_active_pair_alone_goes_to_height_one(dock):
    live(dock, 'ch', echo(100), noise(0.5))
    dock.activate(dock.curves['ch_1'])
    press(dock)
    assert scale(dock, 'ch') == scale(dock, 'ch_1') == pytest.approx(0.01, rel=0.03)


def test_frozen_references_keep_their_ratio_to_the_live_pair(dock):
    live(dock, 'ch', echo(100), noise(0.5))
    assert dock.capture_track(('ch', 'ch_1'), None)
    live(dock, 'ch', echo(200), noise(0.5))
    press(dock)
    references = [item.transform().m22() for item in dock.track_curves]
    assert references == [scale(dock, 'ch'), scale(dock, 'ch_1')]
    dock.reset_position(dock.curves['ch_1'])
    assert [item.transform().m22() for item in dock.track_curves] == [1, 1]


def test_log_axis_only_scales_and_a_mode_change_resets(dock):
    live(dock, 'ch', decay(300) + 3, np.full(len(T), 3.))
    dock.plot_item.ctrl.logYCheck.setChecked(True)
    press(dock)
    assert scale(dock, 'ch') == scale(dock, 'ch_1') == 1
    assert dock.curves['ch'].y() == dock.curves['ch_1'].y() == pytest.approx(-np.log10(303))
    single(dock, 'ref', decay(3) + 0.03)
    dock.activate(dock.curves['ref'])
    press(dock)
    assert dock.curves['ch'].y() == dock.curves['ch_1'].y() == pytest.approx(-2)
    dock.plot_item.ctrl.logYCheck.setChecked(False)
    assert dock.curves['ch'].y() == dock.curves['ch_1'].y() == 0
    assert text(dock, 'ch') == 'ch'


def test_fft_view_uses_the_fft(dock):
    live(dock, 'ch', echo(100) * np.cos(20 * T), 0.01 * echo(100))
    dock.plot_item.ctrl.fftCheck.setChecked(True)
    press(dock)
    shown = dock.curves['ch'].getData()[1] * scale(dock, 'ch') + dock.curves['ch'].y()
    assert shown.max() == pytest.approx(1, abs=0.05)
    assert scale(dock, 'ch') == scale(dock, 'ch_1')


def test_only_the_shown_x_range_counts(dock):
    live(dock, 'ch', echo(100) + echo(1000, center=8, width=0.2), noise(0.5))
    dock.plot_item.vb.setRange(xRange=(2, 6), yRange=(0, 1000), padding=0)
    press(dock)
    assert scale(dock, 'ch') == scale(dock, 'ch_1') == pytest.approx(0.01, rel=0.03)
    low, high = dock.plot_item.vb.viewRange()[1]
    assert low < 0 and 1 < high < 1.3
    np.testing.assert_allclose(dock.plot_item.vb.viewRange()[0], (2, 6))


def test_flat_or_missing_data_are_left_alone(dock):
    live(dock, 'ch', np.zeros(len(T)), np.zeros(len(T)))
    press(dock)
    assert scale(dock, 'ch') == scale(dock, 'ch_1') == 1
    live(dock, 'ch', np.full(len(T), np.nan), np.full(len(T), np.nan))
    press(dock)
    broken = echo(100)
    broken[200:] = np.nan
    live(dock, 'ch', broken, noise(0.5))
    press(dock)
    assert scale(dock, 'ch') == scale(dock, 'ch_1') == pytest.approx(0.01, rel=0.05)


def test_x_offset_is_kept_and_used(dock):
    live(dock, 'a', echo(1, center=4), noise(0.001))
    live(dock, 'b', echo(50, center=6), noise(0.05))
    dock.curves['b'].setPos(-2, 0)
    dock.activate(dock.curves['a'])
    press(dock)
    assert dock.curves['b'].x() == -2
    assert scale(dock, 'b') == scale(dock, 'b_1') == pytest.approx(1 / 50, rel=0.02)


def test_different_shapes_get_equal_heights(dock):
    live(dock, 'a', -echo(3) + 3, noise(0.01))
    live(dock, 'b', echo(60), noise(0.1))
    dock.activate(dock.curves['a'])
    press(dock)
    assert curve_levels(drawn(dock, 'b')) == pytest.approx((0, 3), abs=0.05)
    assert scale(dock, 'b') == scale(dock, 'b_1') > 0


def test_decays_of_different_times_without_active_curve(dock):
    live(dock, 'short', decay(70, 0.8), noise(0.2))
    live(dock, 'long', decay(9, 2), noise(0.02))
    press(dock)
    for name in ('short', 'long'):
        assert drawn(dock, name)[0] == pytest.approx(1, abs=0.02)
        assert drawn(dock, name)[-1] == pytest.approx(0, abs=0.02)


def test_mark_follows_a_manual_scale(dock, mouse):
    live(dock, 'ch', echo(100), noise(0.5))
    press(dock)
    dock.activate(dock.curves['ch'])
    start = place(dock, 9, 0.5)
    mouse.drag(dock.plot_widget, start, start + QPoint(0, -40), Qt.KeyboardModifier.ControlModifier)
    assert text(dock, 'ch') == f"ch ×{scale(dock, 'ch'):.3g}"
    assert scale(dock, 'ch') > scale(dock, 'ch_1')


def test_button_text_in_wide_and_narrow_plots(area, dock):
    assert dock.normalize_button.text() == 'Normalize'
    area.resize(230, 400)
    for _ in range(3):
        QApplication.processEvents()
    assert dock.normalize_button.text() == 'N'
    assert all(button.x() > 0 for button in dock.header_buttons)


# ----- whole path: live data and files -----

def push(window, source, y, label='ch'):
    y = np.asarray(y)
    x = np.broadcast_to(T, y.shape)
    window.meta = dict(operation='plot_xy', name='Dig', rank=1, label=label, Xname='Time', X='us', Yname='Signal',
                       Y='V', Scatter='False', TimeAxis='False', Vline='False', value='')
    window.do_operation(np.array((x, y)), source=source)


def test_live_pair_through_the_main_window(liveplot):
    source = QObject()
    push(liveplot, source, (echo(100), noise(0.5)))
    dock = liveplot.namelist['Dig']
    press(dock)
    push(liveplot, source, (echo(100), noise(0.5, 2)))
    assert scale(dock, 'ch') == scale(dock, 'ch_1') == pytest.approx(0.01, rel=0.03)


@pytest.mark.parametrize('columns', ['x i q', 'x i q comma', 'x i x q comma'])
@pytest.mark.parametrize('path', ['main window', 'plot menu'])
def test_two_curves_of_one_file_are_a_pair(liveplot, dock, tmp_path, monkeypatch, columns, path):
    monkeypatch.setattr(widgets.ldir, 'save', lambda *args: None)
    i, q = echo(100), noise(0.5)
    table = {'x i q': (T, i, q), 'x i q comma': (T, i, q), 'x i x q comma': (T, i, T, q)}[columns]
    end = ',' if 'comma' in columns else ''
    file = tmp_path / 'run.csv'
    file.write_text('# header\n' + ''.join(','.join(f'{v:.8e}' for v in row) + end + '\n' for row in zip(*table)))
    if path == 'main window':
        liveplot.namelist.open_file(str(file))
        dock = liveplot.namelist['run']
    else:
        dock.open_file(str(file))
    QApplication.processEvents()
    assert dock.pairs == {'run_1': 'run_2', 'run_2': 'run_1'}
    press(dock)
    assert scale(dock, 'run_1') == scale(dock, 'run_2') == pytest.approx(0.01, rel=0.03)
    assert unpair(dock, 'run_2')
    press(dock)
    assert scale(dock, 'run_2') > 10 * scale(dock, 'run_1')


def test_two_files_with_one_curve_each_are_not_a_pair(dock, tmp_path, monkeypatch):
    monkeypatch.setattr(widgets.ldir, 'save', lambda *args: None)
    for name, height in (('T1_1', 100), ('T1_2', 4)):
        file = tmp_path / f'{name}.csv'
        np.savetxt(file, np.c_[T, echo(height)], delimiter=',', header='x, y')
        dock.open_file(str(file))
    QApplication.processEvents()
    press(dock)
    assert not dock.pairs
    assert scale(dock, 'T1_2') / scale(dock, 'T1_1') == pytest.approx(25, rel=0.01)
