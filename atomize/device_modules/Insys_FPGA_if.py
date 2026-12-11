#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
from math import floor, ceil
import numpy as np
import atomize.main.local_config as lconf
import atomize.device_modules.config.config_utils as cutil
from atomize.device_modules.Insys_FPGA import Insys_FPGA


class Insys_FPGA_if(Insys_FPGA):
    """
    Insys FPGA for a bridge with an IF (DAC) path only: no MW, RECT_AWG, phase or SYNT2 lines.
    The user sets DETECTION (one per sequence), LASER_1 and LASER_2 with pulser_pulse() and the
    DAC pulses with awg_pulse(). TRIGGER_AWG, AMP_ON and LNA_PROTECT follow the DAC pulses.
    A DETECTION pulse is required: it triggers the ADC, and the card freezes without it.
    LNA_PROTECT is inverted (high = protection off): it mirrors DETECTION outside AMP_ON and the LNA delays around it.
    DAC pulses are moved with awg_shift / awg_increment / awg_pulse_reset / awg_redefine_start; pulser_* functions
    act on DETECTION and LASER pulses only.
    """
    user_channels_pulser = ('DETECTION', 'LASER', 'LASER_1', 'LASER_2')

    def __init__(self):
        path_config_file_if = os.path.join(lconf.load_config_device(), 'Insys_FPGA_if_config.ini')
        specific_parameters_if = cutil.read_specific_parameters(path_config_file_if)
        self.amp_on_lead_if = float(specific_parameters_if['amp_on_lead'])
        self.amp_on_trail_if = float(specific_parameters_if['amp_on_trail'])
        self.lna_delay_after_if = float(specific_parameters_if.get('lna_delay_after', 0))
        self.lna_gap_before_if = float(specific_parameters_if.get('lna_gap_before', 0))
        self.max_dac_time_if = float(specific_parameters_if['max_dac_time'])
        self.min_duty_ratio_if = float(specific_parameters_if['min_duty_ratio'])

        super().__init__()
        self.synt2_line_pulser = False

    def pulser_name(self):
        answer = 'Insys 312.5 MHz MPG (IF bridge)'
        return answer

    def pulser_pulse(self, name = 'P0', channel = 'DETECTION', start = '0 ns', length = '100 ns', \
        delta_start = '0 ns', length_increment = '0 ns', phase_list = []):
        """
        DETECTION (only one), LASER_1 or LASER_2 pulse. TRIGGER_AWG, AMP_ON and LNA_PROTECT are set automatically
        """
        if channel not in self.user_channels_pulser:
            raise ValueError(f'Channel {channel} is not available for the IF bridge; use DETECTION, LASER_1 or LASER_2. '
                'TRIGGER_AWG, AMP_ON and LNA_PROTECT are set automatically from the DAC pulses')
        if channel == 'DETECTION' and any(p['channel'] == 'DETECTION' for p in self.pulse_array_pulser):
            raise ValueError('Only one DETECTION pulse is allowed')
        if name in self._dac_names():
            raise ValueError(f'Pulse name {name} is already used by a DAC pulse')
        super().pulser_pulse(name = name, channel = channel, start = start, length = length, \
            delta_start = delta_start, length_increment = length_increment, phase_list = phase_list)

    def awg_pulse(self, name = 'P0', channel = 'CH0', func = 'SINE', frequency = '200 MHz', phase = 0, delta_phase = 0, phase_list = [], length = '16 ns', sigma = '0 ns', length_increment = '0 ns', start = '0 ns', delta_start = '0 ns', amplitude = 100, n = 1, b = 0.02):
        """
        DAC pulse; its TRIGGER_AWG pulse (same name) is added automatically, except for BLANK
        """
        if name in self.pulse_name_array_pulser:
            raise ValueError(f'Pulse name {name} is already used by a pulser pulse')
        super().awg_pulse(name = name, channel = channel, func = func, frequency = frequency, phase = phase, \
            delta_phase = delta_phase, phase_list = phase_list, length = length, sigma = sigma, \
            length_increment = length_increment, start = start, delta_start = delta_start, \
            amplitude = amplitude, n = n, b = b)
        if func != 'BLANK':
            pulse = self.pulse_array_awg[-1]
            super().pulser_pulse(name = name, channel = 'TRIGGER_AWG', start = pulse['start'], length = pulse['length'])

    def awg_shift(self, *pulses):
        """
        Move the DAC pulses by their delta_start (and step the phase by delta_phase)
        """
        super().awg_shift(*pulses)
        for pulse in self.pulse_array_awg:
            if len(pulses) == 0 or pulse['name'] in pulses:
                d_start = self.time_to_ns_pulser(pulse['delta_start'])
                if d_start != 0:
                    pulse['start'] = f"{self.round_to_closest(self.time_to_ns_pulser(pulse['start']) + d_start, self.awg_grid_ns)} ns"
        self._sync_triggers()

    def awg_redefine_start(self, *, name, start):
        """
        Move DAC pulses to a new start; their TRIGGER_AWG and AMP_ON follow. name and start may be lists
        """
        names = [name] if isinstance(name, str) else list(name)
        starts = [start] if isinstance(start, str) else list(start)
        dac = {p['name']: p for p in self.pulse_array_awg}
        for n, st in zip(names, starts):
            if n not in dac:
                raise ValueError(f'There is no DAC pulse {n}')
            value = self.round_to_closest(self.time_to_ns_pulser(st), self.awg_grid_ns)
            if value < 0:
                raise ValueError(f'Start of the DAC pulse {n} is negative')
            dac[n]['start'] = f'{value} ns'
        self._sync_triggers()

    def awg_increment(self, *pulses):
        super().awg_increment(*pulses)
        self._sync_triggers()

    def awg_pulse_reset(self, *pulses):
        super().awg_pulse_reset(*pulses)
        for pulse, pulse_init in zip(self.pulse_array_awg, self.pulse_array_init_awg):
            if pulse['name'] in pulses:
                pulse['start'] = pulse_init['start']
        self._sync_triggers()

    def pulser_shift(self, *pulses):
        self._refuse_dac_names(pulses)
        super().pulser_shift(*pulses)

    def pulser_increment(self, *pulses):
        self._refuse_dac_names(pulses)
        super().pulser_increment(*pulses)

    def pulser_pulse_reset(self, *pulses, reset_index = True):
        self._refuse_dac_names(pulses)
        super().pulser_pulse_reset(*pulses, reset_index = reset_index)
        self._sync_triggers()

    def pulser_redefine_start(self, *, name, start):
        self._refuse_dac_names(name)
        super().pulser_redefine_start(name = name, start = start)

    def pulser_redefine_delta_start(self, *, name, delta_start):
        self._refuse_dac_names(name)
        super().pulser_redefine_delta_start(name = name, delta_start = delta_start)

    def pulser_redefine_length_increment(self, *, name, length_increment):
        self._refuse_dac_names(name)
        super().pulser_redefine_length_increment(name = name, length_increment = length_increment)

    def pulser_default_synt(self, num, *pulses):
        if num != 1 or len(pulses) != 0:
            raise ValueError('The IF bridge has no SYNT2 line')

    def pulser_update(self):
        self._sync_triggers()
        super().pulser_update()

    def preparing_to_bit_pulse_pulser(self, np_array):
        """
        [channel_bit, start, end] rows in pulser ticks: the user pulses and TRIGGER_AWG,
        plus AMP_ON and LNA_PROTECT built from the DAC pulses
        """
        gates = [p for p in np_array if p['channel'] == 'AWG']
        rows = self.convertion_to_numpy_pulser([p for p in np_array if p['channel'] != 'AWG']).reshape(-1, 3)
        if gates:
            self.awg_pulses_pulser = 1
        detection = rows[rows[:, 0] == 2**self.channel_dict_pulser['DETECTION']]
        if len(detection) == 0:
            raise ValueError('A DETECTION pulse is required; without it the card freezes')
        amp_on = self._amp_on_rows(gates)
        lna = self._lna_protect_rows(detection, amp_on)
        return np.vstack((rows, amp_on, lna)).astype(np.int64)

    def _amp_on_rows(self, gates):
        """
        AMP_ON from (start - amp_on_lead) to (end + amp_on_trail) of every DAC pulse; overlapping
        or touching ones are merged. Checks the DAC pulse time per period (overlaps counted once)
        against max_dac_time and min_duty_ratio (repetition period / DAC pulse time)
        """
        channel = self.channel_dict_pulser['AMP_ON']
        if len(gates) == 0:
            return np.empty((0, 3), dtype = np.int64)

        rows = []
        dac = []
        for p in gates:
            st = self.time_to_ns_pulser(p['start'])
            end = st + self.time_to_ns_pulser(p['length'])
            dac.append((st, end))
            rows.append([1 << channel, floor(round((st - self.amp_on_lead_if) / self.timebase_pulser, 6)), \
                ceil(round((end + self.amp_on_trail_if) / self.timebase_pulser, 6))])
        amp_on = self.process_pulses(np.asarray(rows, dtype = np.int64), channel)
        amp_on[:, 1:] += self.constant_shift_pulser

        dac_time = 0.0
        last = -np.inf
        for st, end in sorted(dac):
            dac_time += max(0.0, end - max(st, last))
            last = max(last, end)
        if round(dac_time, 1) > self.max_dac_time_if:
            raise ValueError(f'DAC pulses are on {round(dac_time, 1)} ns per period, more than max_dac_time ({self.max_dac_time_if} ns)')
        ratio = self._rep_time_ns() / dac_time
        if ratio < self.min_duty_ratio_if:
            raise ValueError(f'DAC pulses are on {round(dac_time, 1)} ns per period: repetition period / DAC pulse time is {ratio:.0f}, '
                f'below min_duty_ratio ({self.min_duty_ratio_if:.0f}); lower the repetition rate or shorten the pulses')
        return amp_on

    def _lna_protect_rows(self, detection, amp_on):
        """
        LNA_PROTECT (high = protection off): high from lna_delay_after after the end of an AMP_ON
        to lna_gap_before before the next AMP_ON, then cut to the DETECTION window
        """
        bit = 2**self.channel_dict_pulser['LNA_PROTECT']
        lead = ceil(round(self.lna_gap_before_if / self.timebase_pulser, 6))
        trail = ceil(round(self.lna_delay_after_if / self.timebase_pulser, 6))
        rows = []
        for _, st, end in detection:
            for _, a_st, a_end in amp_on:
                a_st, a_end = a_st - lead, a_end + trail
                if a_end <= st or a_st >= end:
                    continue
                if a_st > st:
                    rows.append([bit, st, a_st])
                st = max(st, a_end)
                if st >= end:
                    break
            if st < end:
                rows.append([bit, st, end])
        return np.asarray(rows, dtype = np.int64).reshape(-1, 3)

    def _sync_triggers(self):
        """
        Set every TRIGGER_AWG pulse and its 'AWG' pair to the start and length of its DAC pulse
        """
        dac = {p['name']: p for p in self.pulse_array_awg}
        moved = False
        for p in self.pulse_array_pulser:
            if p['channel'] == 'TRIGGER_AWG':
                src = dac.get(p['name'])
                shift = self.trigger_awg_shift
            elif p['channel'] == 'AWG':
                src = dac.get(p['name'][:-3])
                shift = 0
            else:
                continue
            if src is None:
                continue
            start = self.round_to_closest(self.time_to_ns_pulser(src['start']) - shift, self.awg_grid_ns)
            length = self.round_to_closest(self.time_to_ns_pulser(src['length']), self.awg_grid_ns)
            if start != self.time_to_ns_pulser(p['start']) or length != self.time_to_ns_pulser(p['length']):
                p['start'] = f'{start} ns'
                p['length'] = f'{length} ns'
                moved = True
        if moved:
            self.shift_count_pulser = 1
            self.shift_count_awg = 1

    def _dac_names(self):
        return {p['name'] for p in self.pulse_array_awg}

    def _refuse_dac_names(self, names):
        names = [names] if isinstance(names, str) else list(names)
        dac = self._dac_names()
        for name in names:
            if name in dac:
                raise ValueError(f'{name} is a DAC pulse; use awg_shift(), awg_increment() or awg_pulse_reset() to change it')


def main():
    pass

if __name__ == "__main__":
    main()
