#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import ipaddress
import atomize.device_modules.base_device as base
import atomize.general_modules.general_functions as general


class Tesart_Q_band_MW_bridge(base.BaseDevice):
    """Tesart Q-band MW bridge controlled by SCPI over TCP/IP, with hardware-free test mode.

    Draft: written from the SCPI command list only, not yet checked against the device.
    """

    config_file = 'Tesart_Q_band_MW_bridge_config.ini'

    def __init__(self):
        self.reference_dict = {'Internal': 'INT', 'External': 'EXT', 'Auto': 'AUTO'}
        self.switch_dict = {1: [1, 2], 2: [1, 2, 3]}
        self.if_path_list = [1, 2, 3, 4]
        self.network_dict = {'IP': 'IPADDRESS', 'Mask': 'IPMASK', 'Gateway': 'IPDEFGATEWAY', 'MAC': 'MACADDRESS'}

        self.att_min = 0
        self.att_max = 31.5
        self.att_step = 0.5
        self.ref_dac_min = 0
        self.ref_dac_max = 3000
        self.ref_dac_step = 10

        super().__init__()

        self.synthesizer_min = int(self.specific_parameters['synthesizer_min'])
        self.synthesizer_max = int(self.specific_parameters['synthesizer_max'])
        self.synthesizer_step = int(self.specific_parameters['synthesizer_step'])

    def _check(self, condition, message):
        if self.test_flag == 'test':
            assert condition, message
        elif not condition:
            raise ValueError(message)

    def _connect(self):
        self._check(self.config['interface'] == 'ethernet', 'Tesart_Q_band_MW_bridge supports Ethernet only')
        super()._connect()

    def _self_test(self):
        self.device.read_termination = '\n'
        self.device.write_termination = '\n'
        self._query('*IDN?')

    def _init_test_values(self):
        self.test_name = 'Tesart,Q-band MW bridge,0000,1.0'
        self.test_error = '0,No error'
        self.test_temperature = 30.0
        self.test_att = {0: 0.0, 1: 0.0, 2: 0.0, 3: 0.0, 4: 0.0}
        self.test_freq = 14650
        self.test_reference = 'Auto'
        self.test_switch = {1: 1, 2: 1}
        self.test_ref_dac = 1640
        self.test_network = {'IP': '192.168.0.10', 'Mask': '255.255.255.0',
                             'Gateway': '0.0.0.0', 'MAC': '02:11:22:AA:FF:11'}

    def _query(self, command):
        answer = self.device_query(command)
        if isinstance(answer, bytes):
            answer = answer.decode('ascii')
        return answer.strip()

    def _set(self, command):
        self.device_write(command)
        code, description = self._error()
        if code != 0:
            general.message(f'Tesart Q-band MW bridge: {command}: {description}')

    def _error(self):
        answer = self.test_error if self.test_flag == 'test' else self._query('SYSTEM:ERROR?')
        code, _, description = answer.partition(',')
        return int(code), description.strip()

    def _on_grid(self, value, vmin, vmax, step, name, units):
        self._check(vmin <= value <= vmax, f'Incorrect {name}. The available range is from {vmin} {units} to {vmax} {units}')
        rounded = round(value / step) * step
        if rounded != value:
            general.message(f'{name.capitalize()} is rounded to the nearest available {rounded:g} {units}')
        return rounded

    def _attenuator(self, key, command, label, atten):
        self._check(len(atten) <= 1, f'Incorrect argument; attenuation: float [{self.att_min} - {self.att_max}]')
        if len(atten) == 1:
            value = self._on_grid(float(atten[0]), self.att_min, self.att_max, self.att_step, 'attenuation', 'dB')
            if self.test_flag != 'test':
                self._set(f'{command} {value:g}')
            else:
                self.test_att[key] = value
        else:
            value = self.test_att[key] if self.test_flag == 'test' else float(self._query(command + '?'))
            return f'{label}: {value:g} dB'

    #### device specific functions
    def mw_bridge_name(self):
        if self.test_flag != 'test':
            return self._query('*IDN?')
        elif self.test_flag == 'test':
            return self.test_name

    def mw_bridge_reset(self):
        if self.test_flag != 'test':
            self.device_write('*RST')
            self._query('*OPC?')
        elif self.test_flag == 'test':
            pass

    def mw_bridge_telemetry(self):
        if self.test_flag != 'test':
            temperature = float(self._query('SYSTEM:TEMP?'))
        elif self.test_flag == 'test':
            temperature = self.test_temperature
        code, description = self._error()
        return f'Temperature: {temperature:g} C; Error: {code}, {description}'

    def mw_bridge_att(self, *atten):
        return self._attenuator(0, 'ATT', 'Attenuator', atten)

    def mw_bridge_att_if(self, path, *atten):
        self._check(path in self.if_path_list, f'Incorrect IF path; path: {self.if_path_list}')
        return self._attenuator(path, f'PATH{path}:ATT', f'IF{path} Attenuator', atten)

    def mw_bridge_synthesizer(self, *freq):
        self._check(len(freq) <= 1, 'Incorrect argument; freq: int (in MHz)')
        if len(freq) == 1:
            value = int(self._on_grid(int(freq[0]), self.synthesizer_min, self.synthesizer_max,
                                      self.synthesizer_step, 'frequency', 'MHz'))
            if self.test_flag != 'test':
                self._set(f'FREQ:LO {value}')
            else:
                self.test_freq = value
        else:
            value = self.test_freq if self.test_flag == 'test' else int(float(self._query('FREQ:LO?')))
            return f'Frequency: {value} MHz'

    def mw_bridge_reference(self, *source):
        self._check(len(source) <= 1, f'Incorrect argument; source: {list(self.reference_dict)}')
        if len(source) == 1:
            self._check(source[0] in self.reference_dict, f'Incorrect reference source; source: {list(self.reference_dict)}')
            if self.test_flag != 'test':
                self._set(f'FREQ:REFSOURCE {self.reference_dict[source[0]]}')
            else:
                self.test_reference = source[0]
        else:
            if self.test_flag != 'test':
                answer = self._query('FREQ:REFSOURCE?').upper()
                value = next(key for key, val in self.reference_dict.items() if val == answer)
            else:
                value = self.test_reference
            return f'Reference: {value}'

    def mw_bridge_switch(self, number, *channel):
        self._check(number in self.switch_dict, f'Incorrect switch; number: {list(self.switch_dict)}')
        self._check(len(channel) <= 1, f'Incorrect argument; channel: {self.switch_dict[number]}')
        if len(channel) == 1:
            self._check(channel[0] in self.switch_dict[number], f'Incorrect channel; channel: {self.switch_dict[number]}')
            if self.test_flag != 'test':
                self._set(f'STATE:SWITCH{number} {channel[0]}')
            else:
                self.test_switch[number] = channel[0]
        else:
            value = self.test_switch[number] if self.test_flag == 'test' else int(self._query(f'STATE:SWITCH{number}?'))
            return f'Switch {number}: {value}'

    def mw_bridge_ref_dac(self, *voltage):
        self._check(len(voltage) <= 1, f'Incorrect argument; voltage: int [{self.ref_dac_min} - {self.ref_dac_max}] (in mV)')
        if len(voltage) == 1:
            value = int(self._on_grid(int(voltage[0]), self.ref_dac_min, self.ref_dac_max,
                                      self.ref_dac_step, 'voltage', 'mV'))
            if self.test_flag != 'test':
                self._set(f'SYSTEM:CONFIG:REFDAC {value}')
            else:
                self.test_ref_dac = value
        else:
            value = self.test_ref_dac if self.test_flag == 'test' else int(float(self._query('SYSTEM:CONFIG:REFDAC?')))
            return f'Reference DAC: {value} mV'

    def mw_bridge_network(self, setting, *value):
        """Query or set a network setting ('IP', 'Mask', 'Gateway', 'MAC').

        New values are stored in non-volatile memory and take effect after
        a power cycle or mw_bridge_restart().
        """
        self._check(setting in self.network_dict, f'Incorrect setting; setting: {list(self.network_dict)}')
        self._check(len(value) <= 1, 'Incorrect argument; value: str')
        command = f'SYSTEM:CONFIG:{self.network_dict[setting]}'
        if len(value) == 1:
            address = str(value[0])
            if setting == 'MAC':
                octets = address.split(':')
                self._check(len(octets) == 6 and all(len(o) == 2 and all(c in '0123456789abcdefABCDEF' for c in o) for o in octets),
                            'Incorrect MAC address; format: XX:XX:XX:XX:XX:XX')
            else:
                try:
                    ipaddress.IPv4Address(address)
                    if setting == 'Mask':
                        ipaddress.IPv4Network(f'0.0.0.0/{address}')
                    valid = True
                except ValueError:
                    valid = False
                self._check(valid, f'Incorrect {setting}; format: XXX.XXX.XXX.XXX')
            if self.test_flag != 'test':
                self._set(f'{command} {address}')
            else:
                self.test_network[setting] = address
        else:
            answer = self.test_network[setting] if self.test_flag == 'test' else self._query(command + '?')
            return f'{setting}: {answer}'

    def mw_bridge_restart(self):
        if self.test_flag != 'test':
            self.device_write('SYSTEM:SERVER:RESTART')
            self.close_connection()
        elif self.test_flag == 'test':
            pass


def main():
    pass

if __name__ == "__main__":
    main()
