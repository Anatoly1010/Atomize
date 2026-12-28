"""ITC_FC against a simulated serial port that answers like the controller."""
import pathlib
import sys

import pytest
import pyvisa

import atomize.main.local_config as lconf
from atomize.device_modules import ITC_FC as module

CONFIG = pathlib.Path(module.__file__).parent / 'config' / 'ITC_FC_config.ini'
STATUS = ('sn=3 max=9000 field=3480.1230 set=3480.0000 quad=-0.050 pwm=34.800 dac=34.800 temp=nan '
          'pid=1 sweep=0 tune=0 fault=1 wdreset=0')


class Port:
    def __init__(self):
        self.written, self.lines, self.answers = [], [], {}

    def write(self, command):
        self.written.append(command)
        answer = self.answers.get(command, 'OK')
        self.lines.append(answer.pop(0) if isinstance(answer, list) else answer)

    def read(self):
        if not self.lines:
            raise pyvisa.VisaIOError(pyvisa.constants.StatusCode.error_timeout)
        return self.lines.pop(0)

    def flush(self, mask):
        self.lines.clear()


@pytest.fixture
def port(monkeypatch, tmp_path):
    port = Port()
    (tmp_path / CONFIG.name).write_text(CONFIG.read_text())
    monkeypatch.setattr(lconf, 'load_config_device', lambda: str(tmp_path))
    monkeypatch.setattr(module, 'field_param', None)
    monkeypatch.setattr(sys, 'argv', [''])
    monkeypatch.setattr(module.general, 'wait', lambda interval: None)
    monkeypatch.setattr(pyvisa, 'ResourceManager', lambda: type('RM', (), {'open_resource': lambda *a, **k: port})())
    port.config = tmp_path / CONFIG.name
    return port


def test_field_command_and_limit(port):
    fc = module.ITC_FC()
    assert fc.magnet_field(3480.1234) == 3480.123 and port.written == ['CF 3480.123 #13 #10']
    assert fc.magnet_field(9001) is None and len(port.written) == 1


@pytest.mark.parametrize('line, limit', [('max_field = 15000', 15000), ('', 9000)])
def test_limit_from_the_config(port, line, limit):
    port.config.write_text(port.config.read_text().replace('max_field = 9000', line))
    assert module.ITC_FC().max_field == limit


def test_status_skips_old_replies(port):
    fc = module.ITC_FC()
    fc.magnet_field(3480)
    port.flush = lambda mask: None
    port.answers['status?'] = STATUS
    status = fc.magnet_status()
    assert status['field'] == 3480.123 and status['fault'] == 1 and status['temp'] != status['temp']
    assert not any(command.startswith('field') for command in port.written)


def test_status_with_an_older_firmware(port, capsys):
    port.answers['status?'] = 'FAIL'
    assert module.ITC_FC().magnet_status() is None and 'older firmware' in capsys.readouterr().out


@pytest.mark.parametrize('accept', [False, True])
def test_autotune(port, accept, monkeypatch):
    monkeypatch.setattr(module.general, 'wait', lambda interval: port.written.append('wait'))
    port.answers['tune?'] = ['TUNE running state=1 cycles=0', 'TUNE running state=2 cycles=3',
                             'TUNE done kp=1338.0 ki=2.816 overshoot%=15.5 noise=0.0189']
    result = module.ITC_FC().magnet_autotune(accept=accept)
    assert result == {'kp': 1338, 'ki': 2.816, 'overshoot': 15.5, 'noise': 0.0189}
    assert port.written[:2] == ['autotune 3 200', 'wait'] and ('tuneok' in port.written) == accept
    assert not accept or port.written[-2:] == ['wait', 'tuneok']


@pytest.mark.parametrize('answers', [['TUNE done kp=1 ki=1 overshoot%=1 noise=1'],
                                     ['TUNE running state=2 cycles=1', 'TUNE failed reason=window']])
def test_autotune_refused_or_failed(port, answers):
    port.answers['tune?'] = answers
    assert module.ITC_FC().magnet_autotune(accept=True) is None and 'tuneok' not in port.written


@pytest.mark.parametrize('line, fast, accurate', [
    ('', ['KP 100.0', 'KI 0.15', 'KD 0.08', 'TPID 2.0'], ['KP 1000.0', 'KI 0.6', 'KD 0.08', 'TPID 10.0']),
    ('pid_fast = 3060, 1.41, 0, 80\npid_accurate = 3060, 1.41, 0, 80',
     ['KP 3060.0', 'KI 1.41', 'KD 0.0', 'TPID 80.0'], ['KP 3060.0', 'KI 1.41', 'KD 0.0', 'TPID 80.0'])])
def test_gains_from_the_config(port, line, fast, accurate):
    port.config.write_text(port.config.read_text() + '\n' + line + '\n')
    fc = module.ITC_FC()
    fc.magnet_fast()
    fc.magnet_accurate()
    assert port.written == fast + accurate


def test_gains_are_sent_with_pauses(port, monkeypatch):
    monkeypatch.setattr(module.general, 'wait', lambda interval: port.written.append('wait'))
    module.ITC_FC().magnet_pid(3060, 1.41, 0, 80)
    assert port.written == ['KP 3060', 'wait', 'KI 1.41', 'wait', 'KD 0', 'wait', 'TPID 80', 'wait']


def test_wrong_gains_in_the_config(port):
    port.config.write_text(port.config.read_text() + '\npid_fast = 3060, 1.41\n')
    with pytest.raises(ValueError, match='pid_fast'):
        module.ITC_FC()


def test_shim_command(port):
    module.ITC_FC().magnet_shim(25)
    assert port.written == ['pwm 25']
