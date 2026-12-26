import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np
import pytest
from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication
from pyqtgraph.dockarea import DockArea

from atomize.main import local_config as lconf
from atomize.main import widgets
from atomize.main.widgets import CrosshairDock, CrossSectionDock

LEFT, RIGHT, MIDDLE = Qt.MouseButton.LeftButton, Qt.MouseButton.RightButton, Qt.MouseButton.MiddleButton
KEYS = Qt.KeyboardModifier
X = np.arange(101.)
KEPT = []   # Qt and pyqtgraph crash if the application or a plot is destroyed between tests


@pytest.fixture
def area(monkeypatch, tmp_path):
    config = os.path.join(os.path.dirname(widgets.__file__), '..', 'config.ini')
    monkeypatch.setattr(lconf, 'load_config', lambda: (config, str(tmp_path)))
    monkeypatch.setattr(lconf, 'load_scripts', lambda path: str(tmp_path))
    app = QApplication.instance() or QApplication([])
    area = DockArea()
    area.resize(700, 500)
    KEPT.extend((app, area))
    yield area
    area.close()
    app.processEvents()


def show(area, dock):
    area.addDock(dock)
    area.show()
    for _ in range(3):
        QApplication.processEvents()
    return dock


@pytest.fixture
def dock(area):
    dock = CrosshairDock(name='Test')
    for level, name in enumerate(('low', 'mid', 'high')):
        dock.plot(X, np.full(101, float(level)), name=name, scatter='False')
    show(area, dock)
    dock.plot_item.setRange(xRange=(0, 100), yRange=(-1, 3), padding=0)
    QApplication.processEvents()
    return dock


def place(dock, x, y):
    view = dock.plot_widget
    return view.mapFromScene(dock.plot_item.vb.mapViewToScene(QPointF(x, y)))


def send(view, kind, pos, button, buttons, keys):
    port = view.viewport()
    event = QMouseEvent(kind, QPointF(pos), QPointF(port.mapToGlobal(pos)), button, buttons, keys)
    QApplication.sendEvent(port, event)
    QApplication.processEvents()


@pytest.fixture
def mouse(monkeypatch):
    held = [KEYS.NoModifier]
    monkeypatch.setitem(widgets.pg.CONFIG_OPTIONS, 'mouseRateLimit', -1)
    monkeypatch.setattr(widgets.QtGui.QGuiApplication, 'keyboardModifiers', staticmethod(lambda: held[0]))

    def click(view, pos, keys=KEYS.NoModifier, button=LEFT):
        held[0] = keys
        send(view, QEvent.Type.MouseMove, pos, Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, keys)
        send(view, QEvent.Type.MouseButtonPress, pos, button, button, keys)
        send(view, QEvent.Type.MouseButtonRelease, pos, button, Qt.MouseButton.NoButton, keys)
        held[0] = KEYS.NoModifier

    def drag(view, start, stop, keys=KEYS.NoModifier):
        held[0] = keys
        for pos in (start - QPoint(1, 0), start):
            send(view, QEvent.Type.MouseMove, pos, Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, keys)
        send(view, QEvent.Type.MouseButtonPress, start, LEFT, LEFT, keys)
        for step in range(1, 11):
            send(view, QEvent.Type.MouseMove, start + (stop - start) * step / 10, Qt.MouseButton.NoButton, LEFT, keys)
        send(view, QEvent.Type.MouseButtonRelease, stop, LEFT, Qt.MouseButton.NoButton, keys)
        held[0] = KEYS.NoModifier

    click.drag = drag
    return click


def name_pos(dock, name):
    label = dock.legend.getLabel(dock.curves[name])
    return dock.plot_widget.mapFromScene(label.mapToScene(label.rect().center()))


def moved(dock):
    return {name for name, curve in dock.curves.items() if abs(curve.y()) > 0.1}


def scaled(dock):
    return {name for name, curve in dock.curves.items() if abs(curve.transform().m22() - 1) > 0.05}


def test_click_on_curve_or_name_activates_and_keeps_it_on_top(dock, mouse):
    view = dock.plot_widget
    mouse(view, place(dock, 40, 0))
    low, mid = dock.curves['low'], dock.curves['mid']
    assert dock.active_curve is low
    mouse(view, name_pos(dock, 'mid'))
    assert dock.active_curve is mid
    assert mid.zValue() > low.zValue() and mid.zValue() > dock.curves['high'].zValue()
    assert dock.legend.getLabel(mid).opts['bold'] and not dock.legend.getLabel(low).opts['bold']
    mouse.drag(view, place(dock, 30, 2.5), place(dock, 40, 2.8), KEYS.AltModifier)
    assert mid.zValue() > low.zValue()
    mouse(view, name_pos(dock, 'mid'))
    assert dock.active_curve is None
    assert not dock.legend.getLabel(mid).opts['bold']


def test_names_stay_clickable_over_the_curves(dock, mouse):
    view, vb = dock.plot_widget, dock.plot_item.vb
    for under in dock.curves:
        for name in dock.curves:
            dock.activate(None)
            label = dock.legend.getLabel(dock.curves[name])
            level = vb.mapSceneToView(label.mapToScene(label.rect().center())).y()
            for curve in dock.curves.values():
                curve.setData(X, np.full(101, level))
            dock.activate(dock.curves[under])
            QApplication.processEvents()
            mouse(view, name_pos(dock, name))
            assert dock.active_curve is (None if name == under else dock.curves[name]), (under, name)


def test_curve_is_clickable_through_the_gap_in_the_legend(dock, mouse):
    curve = dock.curves['low']
    sample, label = next(item for item in dock.legend.items if item[1].text == 'mid')
    left = sample.mapToScene(sample.boundingRect().topRight())
    right = label.mapToScene(QPointF(0, label.rect().center().y()))
    gap = QPointF((left.x() + right.x()) / 2, right.y())
    curve.setData(X, np.full(101, dock.plot_item.vb.mapSceneToView(gap).y()))
    QApplication.processEvents()
    mouse(dock.plot_widget, dock.plot_widget.mapFromScene(gap))
    assert dock.active_curve is curve


@pytest.mark.parametrize('keys, changed', [(KEYS.AltModifier, moved), (KEYS.ControlModifier, scaled)])
def test_keys_act_on_the_active_curve_from_anywhere(dock, mouse, keys, changed):
    dock.activate(dock.curves['high'])
    start = place(dock, 40, 0)
    mouse.drag(dock.plot_widget, start, start + QPoint(20, -60), keys)
    assert changed(dock) == {'high'}


def test_keys_without_active_curve_need_a_grabbed_one(dock, mouse):
    view = dock.plot_widget
    empty = place(dock, 40, 0.5)
    mouse.drag(view, empty, empty + QPoint(0, 8), KEYS.AltModifier)
    assert not moved(dock) and dock.active_curve is None
    dock.plot_item.setRange(xRange=(0, 100), yRange=(-1, 3), padding=0)
    QApplication.processEvents()
    start = place(dock, 40, 1)
    mouse.drag(view, start, start + QPoint(0, -60), KEYS.AltModifier)
    assert moved(dock) == {'mid'}
    assert dock.active_curve is dock.curves['mid']


def test_move_follows_the_cursor_and_alt_click_resets(dock, mouse):
    curve = dock.curves['high']
    mouse.drag(dock.plot_widget, place(dock, 40, 2), place(dock, 60, 1.5), KEYS.AltModifier)
    assert curve.x() == pytest.approx(20, abs=1)
    assert curve.y() == pytest.approx(-0.5, abs=0.05)
    mouse(dock.plot_widget, place(dock, 70, 1.5), KEYS.AltModifier)
    assert (curve.x(), curve.y()) == (0, 0)


def test_buttons_replace_the_keys_and_exclude_each_other(dock, mouse):
    view = dock.plot_widget
    near = place(dock, 40, 0.3)
    view_range = dock.plot_item.vb.viewRange()
    dock.mode_buttons['move'].click()
    mouse.drag(view, near, near + QPoint(0, -40))
    assert moved(dock) == {'low'}
    dock.mode_buttons['scale'].click()
    assert not dock.mode_buttons['move'].isChecked()
    mouse.drag(view, near, near + QPoint(0, -40))
    assert scaled(dock) == {'low'}
    np.testing.assert_allclose(dock.plot_item.vb.viewRange(), view_range)
    dock.mode_buttons['scale'].click()
    assert view.drag_mode == ''
    mouse.drag(view, near, near + QPoint(80, -80))
    assert not np.allclose(dock.plot_item.vb.viewRange(), view_range)


def test_ruler_button_draws_and_removes_the_ruler(dock, mouse):
    view = dock.plot_widget
    dock.mode_buttons['ruler'].click()
    mouse.drag(view, place(dock, 20, 0.1), place(dock, 60, 0.1))
    assert view._ruler_line.isVisible()
    assert view._ruler_p2['x'] - view._ruler_p1['x'] == pytest.approx(40, abs=1)
    dock.mode_buttons['ruler'].click()
    assert not view._ruler_line.isVisible()


def test_curve_menu(dock, mouse, monkeypatch):
    opened = []
    monkeypatch.setattr(widgets.QtWidgets.QMenu, 'popup', lambda menu, pos: opened.append(menu))
    mouse(dock.plot_widget, name_pos(dock, 'mid'), button=RIGHT)
    actions = {action.text().split('\t')[0]: action for action in opened[0].actions()}
    curve = dock.curves['mid']
    curve.setPos(5, 5)
    actions['Reset shift and scale'].trigger()
    assert (curve.x(), curve.y()) == (0, 0)
    actions['Hide'].trigger()
    assert not curve.isVisible()
    assert any(action.text().startswith('Show') for action in dock.curve_menu(curve).actions())
    actions['Bring to front'].trigger()
    assert dock.active_curve is curve
    actions['Delete'].trigger()
    assert 'mid' not in dock.curves and dock.active_curve is None
    dock.activate(dock.curves['low'])


def test_line_width_returns_after_repeated_highlight(dock):
    curve = dock.curves['low']
    dock.activate(curve)
    dock.activate(curve)
    QTest.qWait(200)
    assert curve.opts['pen'].width() == 1


def test_clear_drops_the_active_curve(dock):
    dock.activate(dock.curves['low'])
    dock.clear()
    assert dock.active_curve is None
    dock.plot(X, X, name='low', scatter='False')
    dock.activate(dock.curves['low'])


def test_header_buttons_shorten_in_a_narrow_plot(area, dock):
    assert [b.text() for b in dock.mode_buttons.values()] == ['Ruler', 'Scale', 'Move']
    area.resize(230, 400)
    for _ in range(3):
        QApplication.processEvents()
    assert dock.width() <= 230
    assert [b.text() for b in dock.mode_buttons.values()] == ['R', 'S', 'M']
    assert all(b.x() > 0 for b in dock.header_buttons)


def test_2d_plot_has_a_ruler_button_only(area, mouse):
    dock = show(area, CrossSectionDock(name='Image'))
    dock.setImage(np.arange(400.).reshape(20, 20), axes={'y': 0, 'x': 1})
    QApplication.processEvents()
    assert list(dock.mode_buttons) == ['ruler']
    assert list(dock.h_cross_dock.mode_buttons) == ['ruler']
    view = dock.img_view.ui.graphicsView
    center = view.viewport().rect().center()
    dock.mode_buttons['ruler'].click()
    mouse.drag(view, center, center + QPoint(60, 40))
    assert dock._ruler_line.isVisible()
    dock.mode_buttons['ruler'].click()
    assert not dock._ruler_line.isVisible()
