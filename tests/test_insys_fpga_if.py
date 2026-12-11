"""Insys_FPGA_if in test mode: TTL rows built from the DAC pulses, the DAC time limits and the refusals."""
import pathlib
import sys

import numpy as np
import pytest

CONFIG_DIR = pathlib.Path(__file__).resolve().parent.parent / "atomize" / "device_modules" / "config"


@pytest.fixture
def pb(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["atomize", "test"])
    monkeypatch.setattr("atomize.main.local_config.load_config_device", lambda: str(CONFIG_DIR))
    from atomize.device_modules.Insys_FPGA import Insys_FPGA
    from atomize.device_modules.Insys_FPGA_if import Insys_FPGA_if
    # the exam_*.ini files of the card are not needed to build sequences
    monkeypatch.setattr(Insys_FPGA, "change_two_ini_files", lambda *a: None)
    monkeypatch.setattr(Insys_FPGA, "change_three_ini_files", lambda *a: None)
    dev = Insys_FPGA_if()
    dev.pulser_repetition_rate('100 Hz')
    return dev


def rows(dev, channel):
    """Pulses of one channel as (start, end) in ns, relative to the sequence zero."""
    bit = 2**dev.channel_dict_pulser[channel]
    r = dev.preparing_to_bit_pulse_pulser(dev.pulse_array_pulser)
    r = r[r[:, 0] == bit]
    shift = dev.constant_shift_pulser
    return sorted((round((s - shift) * 3.2, 1), round((e - shift) * 3.2, 1)) for _, s, e in r.tolist())


def test_amp_on_merged_and_lna_cut(pb):
    pb.pulser_pulse(name='D', channel='DETECTION', start='0 ns', length='3200 ns')
    pb.awg_pulse(name='P1', start='1001.6 ns', length='32 ns', frequency='50 MHz')
    pb.awg_pulse(name='P2', start='1500.8 ns', length='64 ns', frequency='50 MHz')
    assert rows(pb, 'AMP_ON') == [(41.6, 1564.8)]
    assert rows(pb, 'LNA_PROTECT') == [(0.0, 41.6), (1564.8, 3200.0)]
    assert rows(pb, 'TRIGGER_AWG') == [(841.6, 873.6), (1340.8, 1404.8)]
    assert rows(pb, 'AWG') == []
    pb.pulser_update()


def test_separate_amp_on_and_detection_inside_amp_on(pb):
    pb.pulser_pulse(name='D', channel='DETECTION', start='1200 ns', length='1600 ns')
    pb.awg_pulse(name='P1', start='1001.6 ns', length='32 ns', frequency='50 MHz')
    pb.awg_pulse(name='P2', start='3001.6 ns', length='32 ns', frequency='50 MHz')
    assert rows(pb, 'AMP_ON') == [(41.6, 1033.6), (2041.6, 3033.6)]
    assert rows(pb, 'LNA_PROTECT') == [(1200.0, 2041.6)]


def test_lna_protect_delays(pb):
    pb.lna_gap_before_if, pb.lna_delay_after_if = 32, 160
    pb.pulser_pulse(name='D', channel='DETECTION', start='0 ns', length='3200 ns')
    pb.awg_pulse(name='P1', start='1001.6 ns', length='32 ns', frequency='50 MHz')
    assert rows(pb, 'AMP_ON') == [(41.6, 1033.6)]
    assert rows(pb, 'LNA_PROTECT') == [(0.0, 9.6), (1193.6, 3200.0)]
    pb.pulser_redefine_start(name='D', start='1104 ns')
    assert rows(pb, 'LNA_PROTECT') == [(1193.6, 4304.0)]


def test_detection_required(pb):
    pb.awg_pulse(name='P1', start='1001.6 ns', length='32 ns', frequency='50 MHz')
    with pytest.raises(ValueError, match='DETECTION pulse is required'):
        pb.pulser_update()


def test_blank_has_no_trigger_and_no_amp_on(pb):
    pb.pulser_pulse(name='D', channel='DETECTION', start='0 ns', length='800 ns')
    pb.awg_pulse(name='P1', start='1001.6 ns', length='32 ns', frequency='50 MHz')
    pb.awg_pulse(name='B', func='BLANK', start='2000 ns', length='32 ns', frequency='50 MHz')
    assert rows(pb, 'AMP_ON') == [(41.6, 1033.6)]
    assert len(rows(pb, 'TRIGGER_AWG')) == 1


def test_awg_functions_move_trigger_and_amp_on(pb):
    pb.pulser_pulse(name='D', channel='DETECTION', start='0 ns', length='1600 ns', delta_start='32 ns')
    pb.awg_pulse(name='P1', start='1001.6 ns', length='32 ns', frequency='50 MHz', delta_start='16 ns', length_increment='3.2 ns')
    pb.pulser_update()
    pb.awg_shift()
    pb.awg_increment()
    assert rows(pb, 'TRIGGER_AWG') == [(857.6, 892.8)]
    assert rows(pb, 'AMP_ON') == [(57.6, 1052.8)]
    pb.pulser_shift()
    assert rows(pb, 'DETECTION') == [(32.0, 1632.0)]
    assert rows(pb, 'TRIGGER_AWG') == [(857.6, 892.8)]
    pb.pulser_update()
    pb.pulser_pulse_reset()
    assert rows(pb, 'TRIGGER_AWG') == [(857.6, 892.8)]
    pb.awg_pulse_reset()
    assert rows(pb, 'TRIGGER_AWG') == [(841.6, 873.6)]
    assert rows(pb, 'AMP_ON') == [(41.6, 1033.6)]
    pb.pulser_update()


def test_named_awg_shift_moves_only_that_pulse(pb):
    pb.pulser_pulse(name='D', channel='DETECTION', start='0 ns', length='800 ns')
    pb.awg_pulse(name='P1', start='1001.6 ns', length='32 ns', frequency='50 MHz', delta_start='32 ns')
    pb.awg_pulse(name='P2', start='2000 ns', length='32 ns', frequency='50 MHz', delta_start='32 ns')
    pb.awg_shift('P2')
    assert rows(pb, 'TRIGGER_AWG') == [(841.6, 873.6), (1872.0, 1904.0)]
    pb.awg_pulse_reset('P2')
    assert rows(pb, 'TRIGGER_AWG') == [(841.6, 873.6), (1840.0, 1872.0)]


def test_awg_redefine_start(pb):
    pb.pulser_pulse(name='D', channel='DETECTION', start='0 ns', length='800 ns')
    pb.awg_pulse(name='P1', start='1001.6 ns', length='32 ns', frequency='50 MHz')
    pb.awg_pulse(name='P2', start='2000 ns', length='32 ns', frequency='50 MHz')
    pb.awg_redefine_start(name=['P1', 'P2'], start=['1203.2 ns', '3001.6 ns'])
    assert rows(pb, 'TRIGGER_AWG') == [(1043.2, 1075.2), (2841.6, 2873.6)]
    assert rows(pb, 'AMP_ON') == [(243.2, 1235.2), (2041.6, 3033.6)]
    pb.awg_pulse_reset()
    assert rows(pb, 'TRIGGER_AWG') == [(841.6, 873.6), (1840.0, 1872.0)]
    with pytest.raises(ValueError, match='no DAC pulse'):
        pb.awg_redefine_start(name='D', start='0 ns')


def test_awg_redefine_delta_start_and_length_increment(pb):
    pb.pulser_pulse(name='D', channel='DETECTION', start='0 ns', length='800 ns')
    pb.awg_pulse(name='P1', start='1001.6 ns', length='32 ns', frequency='50 MHz')
    pb.awg_redefine_delta_start(name='P1', delta_start='32 ns')
    pb.awg_redefine_length_increment(name='P1', length_increment='6.4 ns')
    pb.awg_shift()
    pb.awg_increment()
    assert rows(pb, 'TRIGGER_AWG') == [(873.6, 912.0)]
    assert rows(pb, 'AMP_ON') == [(73.6, 1072.0)]


@pytest.mark.parametrize("call, message", [
    (lambda d: d.pulser_pulse(name='D2', channel='DETECTION'), 'Only one DETECTION'),
    (lambda d: d.pulser_pulse(name='M', channel='MW'), 'not available'),
    (lambda d: d.pulser_pulse(name='T', channel='TRIGGER_AWG'), 'not available'),
    (lambda d: d.pulser_pulse(name='P1', channel='LASER_1'), 'already used'),
    (lambda d: d.awg_pulse(name='D', start='2000 ns', length='32 ns', frequency='50 MHz'), 'already used'),
    (lambda d: d.pulser_shift('P1'), 'DAC pulse'),
    (lambda d: d.pulser_increment('P1'), 'DAC pulse'),
    (lambda d: d.pulser_pulse_reset('P1'), 'DAC pulse'),
    (lambda d: d.pulser_redefine_delta_start(name='P1', delta_start='3.2 ns'), 'DAC pulse'),
    (lambda d: d.pulser_default_synt(2, 'P1'), 'SYNT2'),
])
def test_refusals(pb, call, message):
    pb.pulser_pulse(name='D', channel='DETECTION', start='0 ns', length='1600 ns')
    pb.awg_pulse(name='P1', start='1001.6 ns', length='32 ns', frequency='50 MHz')
    with pytest.raises(ValueError, match=message):
        call(pb)


def test_dac_time_limit_sums_separate_pulses(pb):
    pb.pulser_pulse(name='D', channel='DETECTION', start='0 ns', length='800 ns')
    pb.awg_pulse(name='P1', start='1001.6 ns', length='1600 ns', frequency='50 MHz')
    # two separate AMP_ON pulses, each shorter than the limit
    pb.awg_pulse(name='P2', start='5001.6 ns', length='1600 ns', frequency='50 MHz')
    with pytest.raises(ValueError, match='max_dac_time'):
        pb.pulser_update()


def test_dac_time_limit_counts_overlap_once(pb):
    pb.pulser_pulse(name='D', channel='DETECTION', start='0 ns', length='800 ns')
    pb.awg_pulse(name='P1', start='1001.6 ns', length='1600 ns', frequency='50 MHz')
    pb.awg_pulse(name='P2', start='1801.6 ns', length='1600 ns', frequency='50 MHz')
    pb.pulser_update()


def test_long_amp_on_is_allowed(pb):
    pb.pulser_pulse(name='D', channel='DETECTION', start='0 ns', length='800 ns')
    for i in range(8):
        pb.awg_pulse(name=f'P{i}', start=f'{1001.6 + 499.2 * i:.1f} ns', length='32 ns', frequency='50 MHz')
    assert rows(pb, 'AMP_ON') == [(41.6, 4528.0)]
    pb.pulser_update()


def test_duty_ratio_uses_dac_pulses(pb):
    pb.pulser_pulse(name='D', channel='DETECTION', start='0 ns', length='800 ns')
    pb.awg_pulse(name='P1', start='1001.6 ns', length='960 ns', frequency='50 MHz')
    pb.pulser_repetition_rate('1000 Hz')
    pb.pulser_update()
    pb.awg_pulse(name='P2', start='2400 ns', length='64 ns', frequency='50 MHz')
    with pytest.raises(ValueError, match='min_duty_ratio'):
        rows(pb, 'AMP_ON')


def test_synt2_line_stays_low(pb, monkeypatch):
    words = []
    monkeypatch.setattr(pb, "gen_GIM_words", lambda w: words.append(np.array(w)))
    pb.pulser_pulse(name='D', channel='DETECTION', start='0 ns', length='1600 ns')
    pb.awg_pulse(name='P1', start='1001.6 ns', length='32 ns', frequency='50 MHz')
    pb.pulser_update()
    synt2 = 2**pb.channel_dict_pulser['SYNT2']
    assert words and not np.any(words[0][:, 0] & synt2)
