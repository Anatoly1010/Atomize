#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import sys
import re
import math
import time
import queue
import ctypes
import tempfile
import threading
from copy import deepcopy
from operator import iconcat
from functools import reduce
from itertools import groupby, chain
from math import remainder, ceil
import numpy as np
import atomize.main.local_config as lconf
import atomize.device_modules.config.config_utils as cutil
import atomize.general_modules.general_functions as general
from atomize.general_modules import insys_status


# Streaming-parser constants used by the v4 buffer-handling path
# (gen_2d_array_from_buffer / pulser_acquisition_cycle / digitizer_get_curve).
# The header signature 0xAA5500FF is re-interpreted as a signed int32.
_HEADER_SIG = np.int32(-1437269761)

# Max time to wait for the GIM "switch complete" status before raising.
_GIM_SWCOMP_TIMEOUT_S = 30.0
_GIM_SWCOMP_POLL_S = 0.0001
# Hybrid swComp wait: busy-poll only the last _GIM_BUSY_TAIL_S before the
# cadence-predicted pack completion (time.sleep() overshoots its argument by
# the hrtimer slack, ~0.1-0.2 ms per call, which costs ~100 ms per
# 1000-phase scan if the wait ends on a sleep). If the bit is still not set
# _GIM_ESTIMATE_SLACK_S past the prediction, the estimate is wrong (first
# pack, settings change) — fall back to sleep-polling to not burn CPU.
_GIM_BUSY_TAIL_S = 0.0008
_GIM_ESTIMATE_SLACK_S = 0.002

_PHASE_SIGN = {
    '+x': 1,  '+': 1,
    '-x': -1, '-': -1,
    '+y': 1j, '+i': 1j,
    '-y': -1j, '-i': -1j,
}


class Insys_FPGA:
    def __init__(self):
        #### Inizialization
        # setting path to *.ini file
        self.path_current_directory = lconf.load_config_device()
        self.path_config_file_pulser = os.path.join(self.path_current_directory, 'PB_Insys_pulser_config.ini')

        self.path_status_file = str(insys_status.status_path())

        # configuration data
        #config = cutil.read_conf_util(self.path_config_file)
        self.specific_parameters_pulser = cutil.read_specific_parameters(self.path_config_file_pulser)

        # Test run parameters
        if len(sys.argv) > 1:
            self.test_flag = sys.argv[1]
        else:
            self.test_flag = 'None'

        # Tracks whether the FPGA board is currently opened by this object.
        # Used to make pulser_close() idempotent and safe to call even when
        # pulser_open() never ran (e.g. an early Stop / an exception before the
        # board was opened). The board can only be released by the process that
        # opened it, so every exit path must reach pulser_close().
        self._brd_open = False
        self._status_owner = None
        self._recovery_required = False
        self._board_released = False

        ####################GIM################################################################################
        # Channel assignments
        self.ch0 = self.specific_parameters_pulser['ch0'] # DETECTION
        self.ch1 = self.specific_parameters_pulser['ch1'] # TRIGGER_AWG 
        self.ch2 = self.specific_parameters_pulser['ch2'] # MW 
        self.ch3 = self.specific_parameters_pulser['ch3'] # AMP_ON 
        self.ch4 = self.specific_parameters_pulser['ch4'] # LNA_PROTECT 
        self.ch5 = self.specific_parameters_pulser['ch5'] # -X 
        self.ch6 = self.specific_parameters_pulser['ch6'] # +Y
        self.ch7 = self.specific_parameters_pulser['ch7'] # AWG
        self.ch8 = self.specific_parameters_pulser['ch8'] # LASER_1
        self.ch9 = self.specific_parameters_pulser['ch9'] # SYNT2
        if 'ch10' not in self.specific_parameters_pulser:
            raise KeyError(f'ch10 (LASER_2) is missing in {self.path_config_file_pulser}; set ch8 = LASER_1, ch9 = SYNT2, ch10 = LASER_2')
        self.ch10 = self.specific_parameters_pulser['ch10'] # LASER_2

        # AWG pulse will be substitued by a shifted RECT_AWG pulse and AMP_ON pulse
        # TRIGGER_AWG is used to trigger AWG card

        self.timebase_dict = {'s': 1000000000, 'ms': 1000000, 'us': 1000, 'ns': 1, }
        # -Y for Mikran bridge is simutaneously turned on -X; +Y
        # that is why there is no -Y channel instead we add both -X and +Y pulses
        # bit 15 of the GIM word is the end-of-sequence flag, so CH14 is the last channel
        self.channel_dict_pulser = {self.ch0: 0, self.ch1: 1, self.ch2: 2, self.ch3: 3, 
            self.ch4: 4, self.ch5: 5, self.ch6: 6, self.ch7: 7, self.ch8: 8, self.ch9: 9, 
            self.ch10: 10, 'CH11': 11, 'CH12': 12, 'CH13': 13, 'CH14': 14, }
        # legacy name of LASER_1
        if 'LASER_1' in self.channel_dict_pulser:
            self.channel_dict_pulser.setdefault('LASER', self.channel_dict_pulser['LASER_1'])
        self.laser_channels_pulser = ('LASER', 'LASER_1', 'LASER_2')
        self.max_laser_length_pulser = 15001.6 # in ns; 15 us on the 3.2 ns grid

        # Limits and Ranges (depends on the exact model):
        self.clock_pulser = float(self.specific_parameters_pulser['clock'])
        self.timebase_pulser = float(float(self.specific_parameters_pulser['timebase'])) # in ns/clock; convertion of clock to ns
        self.repetition_rate_pulser = self.specific_parameters_pulser['default_rep_rate']
        self.auto_defense_pulser = self.specific_parameters_pulser['auto_defense']
        self.max_pulse_length_pulser = float(float(self.specific_parameters_pulser['max_pulse_length'])) # in ns
        self.min_pulse_length_pulser = float(float(self.specific_parameters_pulser['min_pulse_length'])) # in ns

        self.ext_trigger = int(self.specific_parameters_pulser['ext_trigger'])
        if self.ext_trigger == 0:
            self.change_two_ini_files('exam_adc.ini', "StartBaseSource = 7", "StartBaseSource = 0")
            self.change_two_ini_files('exam_edac.ini', "StartBaseSource=7", "StartBaseSource=0")
        elif self.ext_trigger == 1:
            self.change_two_ini_files('exam_adc.ini', "StartBaseSource = 0", "StartBaseSource = 7")
            self.change_two_ini_files('exam_edac.ini', "StartBaseSource=0", "StartBaseSource=7")

        self.ext_clock = int(self.specific_parameters_pulser['ext_clock'])
        self.clock_value = round(float(self.specific_parameters_pulser['clock_value']), 1)

        if self.ext_clock == 0:
            self.change_two_ini_files('exam_adc.ini', "ClockSource = 0x3", "ClockSource = 0x2")
            self.change_two_ini_files('exam_edac.ini', "ClockSource = 0x3", "ClockSource = 0x2")
            self.change_three_ini_files('exam_adc.ini', "BaseClockValue = ", '200.0')
            self.change_three_ini_files('exam_edac.ini', "BaseClockValue = ", '200.0')

        elif self.ext_clock == 1:
            self.change_two_ini_files('exam_adc.ini', "ClockSource = 0x2", "ClockSource = 0x3")
            self.change_two_ini_files('exam_edac.ini', "ClockSource = 0x2", "ClockSource = 0x3")
            self.change_three_ini_files('exam_adc.ini', "BaseClockValue = ", str(self.clock_value) )
            self.change_three_ini_files('exam_edac.ini', "BaseClockValue = ", str(self.clock_value) )

        # minimal distance between two pulses of MW
        # pulse blaster restriction
        self.minimal_distance_pulser = int(float(self.specific_parameters_pulser['minimal_distance'])/self.timebase_pulser) # in clock

        # a constant that use to overcome short instruction for our diagonal amp_on and mw pulses
        # see also add_amp_on_pulses() function; looking for pulses with +-overlap_amp_lna_mw overlap
        self.overlap_amp_lna_mw_pulser = 0 # in clock ### it was 5; 06.03.2023

        # after all manupulations with diagonal amp_on pulses there is a variant
        # when we use several mw pulses with app. 40 ns distance and with the phase different from
        # +x. In this case two phase pulses start to be at the distance less than current minimal distance
        # in 40 ns. That is why a different minimal distance (10 ns) is added for phase pulses
        # see also preparing_to_bit_pulse() function
        self.minimal_distance_phase_pulser = 0 # in clock ### it was 6; 06.10.2021

        # minimal distance for joining AMP_ON and LNA_PROTECT pulses
        # decided to keep it as 12 ns, while for MW pulses the limit is 40 ns
        self.minimal_distance_amp_lna_pulser = 0 # in clock

        # Delays and restrictions
        self.constant_shift_pulser = int(640 / self.timebase_pulser) # in clock; shift of all sequence for not getting negative start times
        self.switch_delay_pulser = int(float(self.specific_parameters_pulser['switch_amp_delay'])/self.timebase_pulser) # in clock; delay for AMP_ON turning on; switch_delay BEFORE MW pulse
        self.switch_protect_delay_pulser = int(float(self.specific_parameters_pulser['switch_protect_delay'])/self.timebase_pulser) # in clock; delay for LNA_PROTECT turning on; switch_protect_delay_pulser BEFORE MW pulse
        self.amp_delay_pulser = int(float(self.specific_parameters_pulser['amp_delay'])/self.timebase_pulser) # in clock; delay for AMP_ON turning off; amp_delay AFTER MW pulse
        self.protect_delay_pulser = int(float(self.specific_parameters_pulser['protect_delay'])/self.timebase_pulser) # in clock; delay for LNA_PROTECT turning off; protect_delay AFTER MW pulse
        self.switch_phase_delay_pulser = int(float(self.specific_parameters_pulser['switch_phase_delay'])) # in ns; delay for FAST_PHASE turning on; switch_phase_delay BEFORE MW pulse
        self.phase_delay_pulser = int(float(self.specific_parameters_pulser['phase_delay'])) # in ns; delay for FAST_PHASE turning off; phase_delay AFTER MW pulse
        
        # currently RECT_AWG is coincide with AMP_ON pulse;
        self.rect_awg_switch_delay_pulser = int(float(self.specific_parameters_pulser['rect_awg_switch_delay'])) # in ns; delay for RECT_AWG turning on; rect_awg_switch_delay BEFORE MW pulse
        self.rect_awg_delay_pulser = int(float(self.specific_parameters_pulser['rect_awg_delay'])) # in ns; delay for RECT_AWG turning off; rect_awg_delay AFTER MW pulse
        self.protect_awg_delay_pulser = int(float(self.specific_parameters_pulser['protect_awg_delay'])/self.timebase_pulser) # in clock; delay for LNA_PROTECT turning off; because of shift a 
        # combination of rect_awg_delay and protect_awg_delay is used

        self.trigger_awg_shift = 160
        self.internal_pause_pulser = '0 us'
        # SYNT2 window edges around the RECT_AWG gate of a SYNT2 pulse; in clock
        self.synt2_lead_pulser = int(round(float(self.specific_parameters_pulser.get('synt2_lead', 16)) / self.timebase_pulser))
        self.synt2_trail_pulser = int(round(float(self.specific_parameters_pulser.get('synt2_trail', 16)) / self.timebase_pulser))
        self.synt2_pulses_pulser = []
        # False for bridges without a SYNT2 line
        self.synt2_line_pulser = True

        # interval that shift the first pulse in the sequence
        # start times of other pulses can be calculated from this time.
        # I. E. first pulse: 
        # pb.pulser_pulse(name ='P0', channel = 'MW', start = '100 ns', length = '20 ns')
        # second: pb.pulser_pulse(name ='P1', channel = 'MW', start = '330 ns', length = '30 ns', delta_start = '10 ns')
        # we will have first pulse at 50 ns (add_shft*2)
        # second at (330 - 100) + 50 = 280 ns
        # if there is no AMP_ON/LNA_PROTECT pulses
        self.add_shift_pulser = int(0) # in ns; *self.timebase

        ####################GIM################################################################################
        if self.test_flag != 'test':
            #pb_core_clock(self.clock)
            self.detection_phase_list = []
            self.pulse_array_pulser = []
            self.phase_array_length_pulser = []
            self.pulse_name_array_pulser = []
            self.pulse_array_init_pulser = []
            self.rep_rate_pulser = (self.repetition_rate_pulser, )
            self.shift_count_pulser = 0
            self.rep_rate_count_pulser = 0
            self.increment_count_pulser = 0
            self.reset_count_pulser = 0
            self.current_phase_index_pulser = 0
            self.awg_pulses_pulser = 0
            self.phase_pulses_pulser = 0
            # Default synt for AWG channel
            self.synt_number = 1

        elif self.test_flag == 'test':
            self.test_rep_rate_pulser = '200 Hz'
            
            self.detection_phase_list = []
            self.pulse_array_pulser = []
            self.phase_array_length_pulser = []
            self.pulse_name_array_pulser = []
            self.pulse_array_init_pulser = []
            self.rep_rate_pulser = (self.repetition_rate_pulser, )
            self.shift_count_pulser = 0
            self.rep_rate_count_pulser = 0
            self.increment_count_pulser = 0
            self.reset_count_pulser = 0
            self.current_phase_index_pulser = 0
            self.awg_pulses_pulser = 0
            self.phase_pulses_pulser = 0
            # Default synt for AWG channel
            self.synt_number = 1

        #### Inizialization
        # setting path to *.ini file
        ####################DAC################################################################################
        self.path_config_file_awg = os.path.join(lconf.load_config_device(), 'PB_Insys_DAC_config.ini')

        # configuration data
        #config = cutil.read_conf_util(self.path_config_file_awg)
        self.specific_parameters_awg = cutil.read_specific_parameters(self.path_config_file_awg)

        # Channel assignments
        self.channel_dict_awg = {'CH0': 0, 'CH1': 1, }
        self.function_dict_awg = {'SINE': 0, 'GAUSS': 1, 'SINC': 2, 'BLANK': 3, 'WURST': 4, 'SECH/TANH': 5, 'TEST': 6, 'TEST2': 7, 'TEST3': 8, }

        # Limits and Ranges (depends on the exact model):
        #clock = float(self.specific_parameters_awg['clock'])
        self.max_pulse_length_awg = int(float(self.specific_parameters_awg['max_pulse_length'])) # in ns
        self.min_pulse_length_awg = int(float(self.specific_parameters_awg['min_pulse_length'])) # in ns
        self.max_freq_awg = int(float(self.specific_parameters_awg['max_freq'])) # in MHz
        self.min_freq_awg = int(float(self.specific_parameters_awg['min_freq'])) # in MHz
        self.phase_shift_ch1_seq_mode_awg = float(self.specific_parameters_awg['ch1_phase_shift']) # in radians
        self.demod_offset_adc = float(self.specific_parameters_awg.get('demod_offset', '0')) # in MHz
        # per-IF transmit I/Q correction table (CH1 phase offset on top of ch1_phase_shift, CH1/CH0 ratio)
        iq_keys = ('iq_cal_freq_mhz', 'iq_cal_dphase_ch1_deg', 'iq_cal_ratio_ch1_ch0')
        if all(k in self.specific_parameters_awg for k in iq_keys):
            iq_cols = [np.array([float(v) for v in self.specific_parameters_awg[k].split(',')]) for k in iq_keys]
            assert(len(iq_cols[0]) >= 1 and len(iq_cols[0]) == len(iq_cols[1]) == len(iq_cols[2])), \
                'Incorrect I/Q calibration table in PB_Insys_DAC_config.ini; iq_cal_* lists must have equal nonzero length'
            assert(np.all(np.diff(iq_cols[0]) > 0)), \
                'Incorrect I/Q calibration table in PB_Insys_DAC_config.ini; iq_cal_freq_MHz must be strictly increasing'
            self.iq_cal_freq_awg = iq_cols[0]
            self.iq_cal_dphase_awg = np.deg2rad(iq_cols[1])
            self.iq_cal_ratio_awg = iq_cols[2]
            self.iq_cal_on_awg = bool(int(float(self.specific_parameters_awg.get('iq_cal_enable', '0'))))
        else:
            self.iq_cal_freq_awg = self.iq_cal_dphase_awg = self.iq_cal_ratio_awg = np.array([])
            self.iq_cal_on_awg = False
        # per-IF receive I/Q mirror coefficient b, keyed by AWG IF = -demodulation frequency
        rx_keys = ('rx_cal_freq_mhz', 'rx_cal_b_re', 'rx_cal_b_im')
        if all(k in self.specific_parameters_awg for k in rx_keys):
            rx_cols = [np.array([float(v) for v in self.specific_parameters_awg[k].split(',')]) for k in rx_keys]
            assert(len(rx_cols[0]) >= 1 and len(rx_cols[0]) == len(rx_cols[1]) == len(rx_cols[2])), \
                'Incorrect receive I/Q table in PB_Insys_DAC_config.ini; rx_cal_* lists must have equal nonzero length'
            assert(np.all(np.diff(rx_cols[0]) > 0)), \
                'Incorrect receive I/Q table in PB_Insys_DAC_config.ini; rx_cal_freq_MHz must be strictly increasing'
            self.rx_cal_freq_adc, self.rx_cal_b_re_adc, self.rx_cal_b_im_adc = rx_cols
            self.rx_cal_on_adc = bool(int(float(self.specific_parameters_awg.get('rx_cal_enable', '0'))))
        else:
            self.rx_cal_freq_adc = self.rx_cal_b_re_adc = self.rx_cal_b_im_adc = np.array([])
            self.rx_cal_on_adc = False

        ###self.phase_x = np.pi/2
        self.maxCAD_awg = 32767 # MaxCADValue of the AWG card - 1
        self.amplitude_max_awg = 260 # mV
        self.amplitude_min_awg = 1 # mV

        ####################ADC################################################################################
        if self.test_flag != 'test':
            self.sample_rate_adc = 2500 # MHz

        elif self.test_flag == 'test':
            self.test_sample_rate_adc = '2500 MHz'

        ####################DAC################################################################################
        # per-pulse waveform cache for the 'Single Joined' DAC buffer, keyed by
        # all waveform-defining parameters (see define_buffer_single_joined_awg)
        self.waveform_cache_awg = {}
        self.cor_version_awg = 0 # bumped on every correction-settings change
        # active time grid (ns) for AWG-related timing: start / length /
        # delta_start / length_increment of TRIGGER_AWG (+ its 'AWG' pair) and
        # awg_pulse(). 3.2 ns (default, one pulser tick) or 0.8 ns (one DAC
        # sample) via awg_time_resolution(). With 0.8 ns the TTL trigger/gate
        # stays on the 3.2 ns pulser grid (hardware) and the sub-tick part is
        # realized as leading zero samples inside the pulse's DAC gate segment
        # (see _trigger_gate_ticks / define_buffer_single_joined_awg).
        # All non-AWG channels always stay on the 3.2 ns grid.
        self.awg_grid_ns = 3.2

        if self.test_flag != 'test':
            # Collect all parameters for AWG settings
            self.sample_rate_awg = 1250 # MHz
            self.amplitude_0_awg = 260 # amlitude for CH0 in mV
            self.amplitude_1_awg = 260 # amlitude for CH0 in mV; 533
            self.single_joined_awg = 0

            # pulse settings
            self.reset_count_awg = 0
            self.shift_count_awg = 0
            self.increment_count_awg = 0
            self.setting_change_count_awg = 0
            self.pulse_array_awg = []
            self.pulse_array_init_awg = []
            self.pulse_name_array_awg = []
            self.pulse_ch0_array_awg = []
            self.pulse_ch1_array_awg = []
            # phase list
            self.current_phase_index_awg = 0
            self.phase_array_length_0_awg = []
            self.phase_array_length_1_awg = []

            # state counter
            self.state_awg = 0

            # update and visualize counters
            self.update_counter_awg = 0
            self.visualize_counter_awg = 0

            # correction
            self.bl_awg = 1
            self.a1_awg = 0
            self.x1_awg = 0
            self.w1_awg = 1
            self.a2_awg = 0
            self.x2_awg = 0
            self.w2_awg = 1
            self.a3_awg = 0
            self.x3_awg = 0
            self.w3_awg = 1
            self.pi2flag_awg = 1
            # in MHz
            self.low_level_awg = 16
            self.limit_awg = 23
            # resonator-correction model: 'measured' (triple-Lorentzian magnitude
            # fit) or 'ideal' (RLC with f0/Q, amplitude + optional phase).
            self.cor_model_awg = 'measured'
            self.f0_awg = 9700      # resonator centre (MHz), ideal model
            self.q_awg = 88         # loaded Q, ideal model
            self.lo_awg = None      # synthesizer (MHz); None = LO at f0
            self.phase_cor_awg = 0  # 1 = also predistort phase (ideal model)
            self.cor_enable_awg = 0 # 1 once awg_correction() has been called
            # optional measured complex transfer for the 'measured' model: when
            # set, its magnitude AND phase are used (otherwise the triple-
            # Lorentzian magnitude-only fit above). meas_freq is absolute MW
            # frequency in MHz; meas_H is the complex transfer at those points.
            self.meas_freq_awg = None
            self.meas_H_awg = None

        elif self.test_flag == 'test':
            self.test_sample_rate_awg = '1250 MHz'

            self.test_channel_awg = 'CH0'
            self.test_amplitude_awg = '250 mV'
            
            # Collect all parameters for AWG settings
            self.sample_rate_awg = 1250 
            self.amplitude_0_awg = 260
            self.amplitude_1_awg = 260
            self.single_joined_awg = 0

            # pulse settings
            self.reset_count_awg = 0
            self.shift_count_awg = 0
            self.increment_count_awg = 0
            self.setting_change_count_awg = 0
            self.pulse_array_awg = []
            self.pulse_array_init_awg = []
            self.pulse_name_array_awg = []
            self.pulse_ch0_array_awg = []
            self.pulse_ch1_array_awg = []
            # phase list
            self.current_phase_index_awg = 0
            self.phase_array_length_0_awg = []
            self.phase_array_length_1_awg = []

            # state counter
            self.state_awg = 0
            
            # update and visualize counters
            self.update_counter_awg = 0
            self.visualize_counter_awg = 0
            
            # correction
            self.bl_awg = 1
            self.a1_awg = 0
            self.x1_awg = 0
            self.w1_awg = 1
            self.a2_awg = 0
            self.x2_awg = 0
            self.w2_awg = 1
            self.a3_awg = 0
            self.x3_awg = 0
            self.w3_awg = 1
            self.pi2flag_awg = 1

            # in MHz
            self.low_level_awg = 16
            self.limit_awg = 23
            # resonator-correction model: 'measured' (triple-Lorentzian magnitude
            # fit) or 'ideal' (RLC with f0/Q, amplitude + optional phase).
            self.cor_model_awg = 'measured'
            self.f0_awg = 9700      # resonator centre (MHz), ideal model
            self.q_awg = 88         # loaded Q, ideal model
            self.lo_awg = None      # synthesizer (MHz); None = LO at f0
            self.phase_cor_awg = 0  # 1 = also predistort phase (ideal model)
            self.cor_enable_awg = 0 # 1 once awg_correction() has been called
            # optional measured complex transfer for the 'measured' model: when
            # set, its magnitude AND phase are used (otherwise the triple-
            # Lorentzian magnitude-only fit above). meas_freq is absolute MW
            # frequency in MHz; meas_H is the complex transfer at those points.
            self.meas_freq_awg = None
            self.meas_H_awg = None

        ####################INSYS BOARD###########################################################################
        if self.test_flag != 'test':
            
            file_brdLib = 'libNvsbLib.so'
            #path_brdLib = "/".join(  (*(__file__.split("/")), )[:-3] + ("libs", ) + (file_brdLib, ) )
            path_brdLib = os.path.join(lconf.ROOT_DIR, "libs", file_brdLib)
            
            brdLib = ctypes.cdll.LoadLibrary(path_brdLib)
            
            #===========================
            brdLib.initBrd.restype                = ctypes.c_int32
            self.initBrd                          = brdLib.initBrd

            brdLib.closeBrd.restype               = ctypes.c_int32
            self.closeBrd                         = brdLib.closeBrd

            brdLib.getDAC_ChanNum.restype         = ctypes.c_int32
            self.getDAC_ChanNum                   = brdLib.getDAC_ChanNum

            brdLib.getStrmBufSizeb.restype        = ctypes.c_int32
            self.getStrmBufSizeb                  = brdLib.getStrmBufSizeb

            brdLib.rst_GIM.restype                = ctypes.c_int32
            self.rst_GIM                          = brdLib.rst_GIM

            brdLib.setZero_GIM.restype            = ctypes.c_int32
            self.setZero_GIM                      = brdLib.setZero_GIM

            brdLib.setSync_GIM.restype            = ctypes.c_int32
            self.setSync_GIM                      = brdLib.setSync_GIM

            brdLib.getGIM_swComp_GIM_status.restype = ctypes.c_int32
            self.getGIM_swComp_GIM_status           = brdLib.getGIM_swComp_GIM_status

            brdLib.DAC_Start.restype              = ctypes.c_int32
            self.DAC_Start                        = brdLib.DAC_Start

            brdLib.AdcStreamStart.restype         = ctypes.c_int32
            self.AdcStreamStart                   = brdLib.AdcStreamStart
             
            brdLib.AdcStreamGetBufState.restype   = ctypes.c_int32
            self.AdcStreamGetBufState             = brdLib.AdcStreamGetBufState

            brdLib.AdcStreamGetBuf_ptr.restype    = ctypes.POINTER(ctypes.c_int32)
            self.AdcStreamGetBuf_ptr              = brdLib.AdcStreamGetBuf_ptr

            brdLib.getStreamBufNum.restype        = ctypes.c_int32
            self.getStreamBufNum                  = brdLib.getStreamBufNum

            #===========================
            brdLib.write_DAC_data.restype         = ctypes.c_int
            brdLib.write_DAC_data.argtypes        = [ctypes.POINTER(ctypes.c_int16), ctypes.c_int]
            self.write_DAC_data                   = brdLib.write_DAC_data

            brdLib.rstDACFIFO_GIM.restype         = ctypes.c_int32
            brdLib.rstDACFIFO_GIM.argtypes        = [ctypes.c_int]
            self.rstDACFIFO_GIM                   = brdLib.rstDACFIFO_GIM

            brdLib.setDACWriteEnable_GIM.restype  = ctypes.c_int32
            brdLib.setDACWriteEnable_GIM.argtypes = [ctypes.c_int, ctypes.c_int]
            self.setDACWriteEnable_GIM            = brdLib.setDACWriteEnable_GIM

            brdLib.rstFIFO_GIM.restype            = ctypes.c_int32
            brdLib.rstFIFO_GIM.argtypes           = [ctypes.c_int]
            self.rstFIFO_GIM                      = brdLib.rstFIFO_GIM

            brdLib.setWriteEnable_GIM.restype     = ctypes.c_int32
            brdLib.setWriteEnable_GIM.argtypes    = [ctypes.c_int, ctypes.c_int]
            self.setWriteEnable_GIM               = brdLib.setWriteEnable_GIM

            brdLib.setFIFOCnt_GIM.restype         = ctypes.c_int32
            brdLib.setFIFOCnt_GIM.argtypes        = [ctypes.c_int, ctypes.c_int]
            self.setFIFOCnt_GIM                   = brdLib.setFIFOCnt_GIM 

            brdLib.set1stChanImpLen_GIM.restype   = ctypes.c_int32
            brdLib.set1stChanImpLen_GIM.argtypes  = [ctypes.c_int, ctypes.c_int]
            self.set1stChanImpLen_GIM             = brdLib.set1stChanImpLen_GIM

            brdLib.setId_GIM.restype              = ctypes.c_int32
            brdLib.setId_GIM.argtypes             = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
            self.setId_GIM                        = brdLib.setId_GIM

            brdLib.setGIM_mode.restype            = ctypes.c_int32
            brdLib.setGIM_mode.argtypes           = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
            self.setGIM_mode                      = brdLib.setGIM_mode

            brdLib.setDACEnable_GIM.restype       = ctypes.c_int32
            brdLib.setDACEnable_GIM.argtypes      = [ctypes.c_int]
            self.setDACEnable_GIM                 = brdLib.setDACEnable_GIM

            brdLib.setEnable_GIM.restype          = ctypes.c_int32
            brdLib.setEnable_GIM.argtypes         = [ctypes.c_int]
            self.setEnable_GIM                    = brdLib.setEnable_GIM

            brdLib.setSelect_GIM.restype          = ctypes.c_int32
            brdLib.setSelect_GIM.argtypes         = [ctypes.c_int]
            self.setSelect_GIM                    = brdLib.setSelect_GIM

            brdLib.setSwitchEn_GIM.restype        = ctypes.c_int32
            brdLib.setSwitchEn_GIM.argtypes       = [ctypes.c_int]
            self.setSwitchEn_GIM                  = brdLib.setSwitchEn_GIM

            brdLib.writeIP.restype                = ctypes.c_int32
            brdLib.writeIP.argtypes               = [ctypes.POINTER(ctypes.c_int32), ctypes.c_int32]
            self.writeIP                          = brdLib.writeIP

            brdLib.AdcStreamGetBuf_buf.restype    = ctypes.c_int32
            brdLib.AdcStreamGetBuf_buf.argtypes   = [ctypes.POINTER(ctypes.c_int)]
            self.AdcStreamGetBuf_buf              = brdLib.AdcStreamGetBuf_buf
            

            self.nIP_No_brd                        = 0
            self.gimSum_brd                        = 1
            self.nStrmBufTotalCnt_brd              = 0
            self.nBufToClcNum_brd                  = 0
            self.nIP_NoKeeper_brd                  = -1
            # detection sub-tick residual (DAC samples 0..3) per pack id;
            # filled by write_data_GIM_brd. Data rows after the phase-combine
            # are POINT indices: row -> pack id = row * _det_rows_phases
            # (the residual is constant across the phases of a point).
            self.det_residual_by_nid               = {}
            self._det_rows_phases                  = 1
            self._det_fine_warned                  = 0
            self._det_fine_edge_warned             = 0
            
            self.data_buf_IP_GIM_brd               = []
            self.flag_sum_brd                      = 1 # 1 - average mode; 0 - single mode
            self._rep_time_cache                   = None

            self.data_raw                          = np.zeros(10, dtype = np.int32 )
            self.count_nip                         = np.zeros(10, dtype = np.int32 )
            self.answer                            = np.zeros(10, dtype = np.complex64 )
            self.data_raw                          += self.data_raw

            self.flag_buffer_cut                   = 0
            self.nid_split                         = -1
            
            self.nid_prev                          = -1

            self.nid_pc_prev                       = 0
            self.nid_pc_prev_no_reset              = 0
            self.n_scans                           = 0
            self.ind_test                          = []
            self.correction                        = 0
            self.m                                 = 0

            self.adc_window                        = 0
            self.dac_window                        = 0
            self.flag_adc_buffer                   = 0
            self.flag_phase_cycle                  = 0
            self.buffer_ready                      = 0
            self.phases                            = 1
            self.N_IP                              = 0
            self.reset_count_nip                   = 0
            self.sub_flag                          = 0
            self.reset_flag                        = 0
            self.start                             = 0
            self.adc_sens                          = 1500 / 32768
            self.sample_rate                       = 2500 # MHz
            self.win_left                          = 0
            self.win_right                         = 2
            self.dec_coef                          = 1
            self._acc_dec                          = 1
            # v6 background buffer processing (see _acq_worker_loop):
            # 1 = parse/accumulate/finalize in a worker thread (default),
            # 0 = synchronous v5 path. Toggle via digitizer_processing_thread().
            self.proc_thread                       = 1
            self._acq_worker                       = None
            self._acq_queue                        = None
            self._acq_pool                         = None
            self._acq_pool_bufsize                 = 0
            self._acq_lock                         = threading.Lock()
            self._acq_dirty                        = None
            self._acq_pending                      = 0
            self._acq_error                        = None
            self.awg_start                         = 0

            self.mes                               = 0
            self.l_mode                            = 0
            self.overlap_flag                      = True

            # v4 streaming-parser state. tail_carry holds the partial
            # packet (header + start of payload) cut at a buffer boundary,
            # to be reassembled with the next buffer's leading bytes.
            # _last_processed_nid carries across buffers for the optional
            # skip_redundant=True dedup path.
            self.tail_carry                        = np.empty(0, dtype=np.int32)
            self._last_processed_nid               = -1
            self._live_fresh                       = 1

        elif self.test_flag == 'test':

            self.nIP_No_brd                        = 0
            self.gimSum_brd                        = 1
            self.nStrmBufTotalCnt_brd              = 0
            self.nBufToClcNum_brd                  = 0
            self.nIP_NoKeeper_brd                  = -1
            # detection sub-tick residual (DAC samples 0..3) per pack id;
            # filled by write_data_GIM_brd. Data rows after the phase-combine
            # are POINT indices: row -> pack id = row * _det_rows_phases
            # (the residual is constant across the phases of a point).
            self.det_residual_by_nid               = {}
            self._det_rows_phases                  = 1
            self._det_fine_warned                  = 0
            self._det_fine_edge_warned             = 0
            
            self.data_buf_IP_GIM_brd               = []
            self.flag_sum_brd                      = 1
            self._rep_time_cache                   = None

            self.data_raw                          = np.zeros(10, dtype = np.int32 )
            self.count_nip                         = np.zeros(10, dtype = np.int32 )
            self.answer                            = np.zeros(10, dtype = np.complex64 )
            self.data_raw                          += self.data_raw

            self.flag_buffer_cut                   = 0
            self.nid_split                         = -1

            self.nid_prev                          = -1

            self.nid_pc_prev                       = 0
            self.nid_pc_prev_no_reset              = 0
            self.n_scans                           = 0
            self.ind_test                          = []
            self.correction                        = 0
            self.m                                 = 0

            self.adc_window                        = 0
            self.dac_window                        = 0
            self.flag_adc_buffer                   = 0
            self.flag_phase_cycle                  = 0
            self.buffer_ready                      = 1

            self.phases                            = 1
            self.N_IP                              = 0
            self.reset_count_nip                   = 0
            self.sub_flag                          = 0
            self.reset_flag                        = 0
            self.start                             = 0
            self.adc_sens                          = 1500 / 32768
            self.sample_rate                       = 2500 # MHz
            self.win_left                          = 0
            self.win_right                         = 2
            self.dec_coef                          = 1
            self._acc_dec                          = 1
            # v6 background buffer processing (see _acq_worker_loop):
            # 1 = parse/accumulate/finalize in a worker thread (default),
            # 0 = synchronous v5 path. Toggle via digitizer_processing_thread().
            self.proc_thread                       = 1
            self._acq_worker                       = None
            self._acq_queue                        = None
            self._acq_pool                         = None
            self._acq_pool_bufsize                 = 0
            self._acq_lock                         = threading.Lock()
            self._acq_dirty                        = None
            self._acq_pending                      = 0
            self._acq_error                        = None
            self.awg_start                         = 0

            self.mes                               = 0
            self.l_mode                            = 0
            self.overlap_flag                      = True

            # v4 streaming-parser state (mirrored from the non-test branch).
            self.tail_carry                        = np.empty(0, dtype=np.int32)
            self._last_processed_nid               = -1
            self._live_fresh                       = 1

    # Module functions
    ####################GIM#################
    def pulser_name(self):
        answer = 'Insys 312.5 MHz MPG'
        return answer

    def pulser_pulse(self, name = 'P0', channel = 'DETECTION', start = '0 ns', length = '100 ns', \
        delta_start = '0 ns', length_increment = '0 ns', phase_list = []):
        """
        , default_source = 0
        A function that added a new pulse at specified channel. The possible arguments:
        NAME, CHANNEL, START, LENGTH, DELTA_START, LENGTH_INCREMENT, PHASE_SEQUENCE
        """
        if self.test_flag != 'test':
            pulse = {'name': name, 'channel': channel, 'start': start, 'length': length, 'delta_start' : delta_start, 'length_increment': length_increment, 'phase_list': phase_list}
            #mod
            #, 'default_source': default_source

            # TRIGGER_AWG timing lives on the (possibly 0.8 ns) AWG grid;
            # every other channel stays on the 3.2 ns pulser grid -- except
            # the DETECTION start/delta_start, which may move on the AWG grid
            # (the sub-tick window residual is corrected at readout)
            time_grid = self.awg_grid_ns if channel == 'TRIGGER_AWG' else self.timebase_pulser
            move_grid = self.awg_grid_ns if channel in ('TRIGGER_AWG', 'DETECTION') else self.timebase_pulser

            temp_length = length.split(" ")
            if temp_length[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_length[1]]
                p_length_raw = coef*float(temp_length[0])

                p_length = self.round_to_closest(p_length_raw, time_grid)
                if p_length != p_length_raw:
                    general.message(f"Pulse Length of {p_length_raw} is not divisible by {time_grid}. The closest available Pulse Length of {p_length} ns is used")

                pulse['length'] = str(p_length) + ' ns'

                if channel == 'DETECTION':
                    self.adc_window = int( self.adc_window + ceil(p_length / self.timebase_pulser) )
                    self.detection_phase_list = list(phase_list)
                    #self.win_right = self.adc_window - 1
                elif channel == 'TRIGGER_AWG':
                    # dac_window (gate length in 3.2 ns ticks) is accumulated
                    # after the start block below: with a sub-tick start the
                    # gate is floor(start)..ceil(start + length) and can span
                    # one tick more than ceil(length / 3.2)
                    pulse_awg = {'name': name + 'AWG', 'channel': 'AWG', 'start': start, 'length': length, 'delta_start' : delta_start, 'length_increment': length_increment, 'phase_list': phase_list}
                    self.pulse_array_pulser.append( pulse_awg )
                    self.pulse_name_array_pulser.append( pulse['name'] )

            temp_start = start.split(" ")
            if temp_start[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_start[1]]
                p_start_raw = coef*float(temp_start[0])

                if channel != 'TRIGGER_AWG':
                    start_grid = self.awg_grid_ns if channel == 'DETECTION' else 3.2
                    p_start = self.round_to_closest(p_start_raw, start_grid)
                    if p_start != p_start_raw:
                        general.message(f"Pulse Start of {p_start_raw} is not divisible by 3.2. The closest available Pulse Start of {p_start} ns is used")
                else:
                    p_start = self.round_to_closest(p_start_raw - self.trigger_awg_shift, time_grid)

                pulse['start'] = str(p_start) + ' ns'

                # gate accounting needs a valid length too (p_length is only
                # bound when the length unit parsed); guarding it keeps the
                # historical silent skip on a malformed length string
                if channel == 'TRIGGER_AWG' and temp_length[1] in self.timebase_dict:
                    t0, t1, k_pad = self._trigger_gate_ticks(f'{p_start} ns', f'{p_length} ns')
                    self.dac_window = int( self.dac_window + (t1 - t0) )

            temp_delta_start = delta_start.split(" ")
            if temp_delta_start[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_delta_start[1]]
                p_delta_start_raw = coef*float(temp_delta_start[0])

                p_delta_start = self.round_to_closest(p_delta_start_raw, move_grid)
                if p_delta_start != p_delta_start_raw:
                    general.message(f"Pulse Delta Start of {p_delta_start_raw} is not divisible by {move_grid}. The closest available Pulse Delta Start of {p_delta_start} ns is used")

                pulse['delta_start'] = str(p_delta_start) + ' ns'

            temp_length_increment = length_increment.split(" ")
            if temp_length_increment[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_length_increment[1]]
                p_length_increment_raw = coef*float(temp_length_increment[0])

                p_length_increment = self.round_to_closest(p_length_increment_raw, time_grid)
                if p_length_increment != p_length_increment_raw:
                    general.message(f"Pulse Length Increment of {p_length_increment_raw} is not divisible by {time_grid}. The closest available Pulse Length Increment of {p_length_increment} ns is used")

                pulse['length_increment'] = str(p_length_increment) + ' ns'

            self.pulse_array_pulser.append( pulse )
            # for saving the initial pulse_array_pulser without increments
            # deepcopy helps to create a TRULY NEW array and not a link to the object
            self.pulse_array_init_pulser = deepcopy( self.pulse_array_pulser )
            # pulse_name array
            self.pulse_name_array_pulser.append( pulse['name'] )
            # for correcting AMP_ON (PB restriction in 10 ns minimal instruction) according to phase pulses
            if channel == 'MW':
                self.phase_array_length_pulser.append(len(list(phase_list)))

        elif self.test_flag == 'test':

            pulse = {'name': name, 'channel': channel, 'start': start, \
                'length': length, 'delta_start' : delta_start, 'length_increment': length_increment, 'phase_list': phase_list}
            #mod
            #, 'default_source': default_source
            
            # phase_list's length
            if channel == 'MW':
                self.phase_array_length_pulser.append(len(list(phase_list)))
            elif channel == 'DETECTION':
                self.detection_phase_list = list(phase_list)
                self.phase_array_length_pulser.append(len(self.detection_phase_list))
                self.phase_array_length_0_awg.append(len(self.detection_phase_list))

                ###assert( len(list(phase_list)) ) == 0, 'DETECTION pulse should not have phase'

            # Checks
            # two equal names
            temp_name = str(name)
            set_from_list = set(self.pulse_name_array_pulser)
            if temp_name in set_from_list:
                assert (1 == 2), 'Two pulses have the same name. Please, rename'

            self.pulse_name_array_pulser.append( pulse['name'] )

            # TRIGGER_AWG timing lives on the (possibly 0.8 ns) AWG grid;
            # every other channel stays on the 3.2 ns pulser grid -- except
            # the DETECTION start/delta_start, which may move on the AWG grid
            # (the sub-tick window residual is corrected at readout)
            time_grid = self.awg_grid_ns if channel == 'TRIGGER_AWG' else self.timebase_pulser
            move_grid = self.awg_grid_ns if channel in ('TRIGGER_AWG', 'DETECTION') else self.timebase_pulser

            temp_length = length.split(" ")
            if temp_length[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_length[1]]
                p_length_raw = coef*float(temp_length[0])

                p_length = self.round_to_closest(p_length_raw, time_grid)
                if p_length != p_length_raw:
                    general.message(f"Pulse Length is not divisible by {time_grid}. The closest available Pulse Length of {p_length} is used")

                pulse['length'] = str(p_length) + ' ns'

                assert( round(remainder(p_length, time_grid), 2) == 0), f'Pulse length should be divisible by {time_grid}'

                if channel == 'DETECTION':
                    self.adc_window = int( self.adc_window + ceil(p_length / self.timebase_pulser) )
                    assert( self.adc_window <= 4000 ), 'Maximum DETECTION WINDOW is 12800 ns'
                    #self.win_right = self.adc_window - 1
                elif channel == 'TRIGGER_AWG':
                    # dac_window is accumulated after the start block below
                    # (the gate is floor(start)..ceil(start + length) ticks)
                    pulse_awg = {'name': name + 'AWG', 'channel': 'AWG', 'start': start, 'length': length, 'delta_start' : delta_start,\
                            'length_increment': length_increment, 'phase_list': phase_list}
                    self.pulse_array_pulser.append( pulse_awg )
                    self.pulse_name_array_pulser.append( pulse['name'] )

                assert(channel != 'SYNT2'), 'SYNT2 is set automatically; use pulser_default_synt()'
                if channel in self.laser_channels_pulser:
                    assert(p_length <= self.max_laser_length_pulser), f'LASER pulse is longer than maximum available length ({self.max_laser_length_pulser} ns)'
                elif channel != 'DETECTION':
                    assert(p_length >= self.min_pulse_length_pulser), 'Pulse is shorter than minimum available length (' + str(self.min_pulse_length_pulser) +' ns)'
                    assert(p_length <  self.max_pulse_length_pulser), 'Pulse is longer than maximum available length (' + str(self.max_pulse_length_pulser) +' ns)'
            else:
                assert( 1 == 2 ), 'Incorrect time dimension (s, ms, us, ns)'

            temp_start = start.split(" ")
            if temp_start[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_start[1]]
                p_start_raw = coef*float(temp_start[0])

                if channel != 'TRIGGER_AWG':
                    start_grid = self.awg_grid_ns if channel == 'DETECTION' else 3.2
                    p_start = self.round_to_closest(p_start_raw, start_grid)
                    if p_start != p_start_raw:
                        general.message(f"Pulse Start of {p_start_raw} is not divisible by 3.2. The closest available Pulse Start of {p_start} ns is used")
                else:
                    p_start = self.round_to_closest(p_start_raw - self.trigger_awg_shift, time_grid)

                pulse['start'] = str(p_start) + ' ns'
                if p_start != p_start_raw:
                    general.message(f"Pulse Start is not divisible by {move_grid}. The closest available Pulse Start of {p_start} ns is used")

                pulse['start'] = str(p_start) + ' ns'

                assert(round(remainder(p_start, move_grid), 2) == 0), f'Pulse start should be divisible by {move_grid}'
                #assert(p_start >= 0), 'Pulse start is a negative number'

                if channel == 'TRIGGER_AWG':
                    t0, t1, k_pad = self._trigger_gate_ticks(f'{p_start} ns', f'{p_length} ns')
                    self.dac_window = int( self.dac_window + (t1 - t0) )
            else:
                assert( 1 == 2 ), 'Incorrect time dimension (s, ms, us, ns)'

            temp_delta_start = delta_start.split(" ")
            if temp_delta_start[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_delta_start[1]]
                p_delta_start_raw = coef*float(temp_delta_start[0])

                p_delta_start = self.round_to_closest(p_delta_start_raw, move_grid)
                if p_delta_start != p_delta_start_raw:
                    general.message(f"Pulse Delta Start is not divisible by {move_grid}. The closest available Pulse Delta Start of {p_delta_start} ns is used")

                pulse['delta_start'] = str(p_delta_start) + ' ns'

                assert(round(remainder(p_delta_start, move_grid), 2) == 0), f'Pulse delta start should be divisible by {move_grid}'
                assert(p_delta_start >= 0), 'Pulse delta start is a negative number'
            else:
                assert( 1 == 2 ), 'Incorrect time dimension (s, ms, us, ns)'

            temp_length_increment = length_increment.split(" ")
            if temp_length_increment[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_length_increment[1]]
                p_length_increment_raw = coef*float(temp_length_increment[0])

                p_length_increment = self.round_to_closest(p_length_increment_raw, time_grid)
                if p_length_increment != p_length_increment_raw:
                    general.message(f"Pulse Length Increment is not divisible by {time_grid}. The closest available Pulse Length Increment of {p_length_increment} ns is used")

                pulse['length_increment'] = str(p_length_increment) + ' ns'

                assert(round(remainder(p_length_increment, time_grid), 2) == 0), f'Pulse length increment should be divisible by {time_grid}'
                assert (p_length_increment >= 0 and p_length_increment < self.max_pulse_length_pulser), \
                'Pulse length increment is longer than maximum available length or negative'
            else:
                assert( 1 == 2 ), 'Incorrect time dimension (s, ms, us, ns)'

            if channel in self.channel_dict_pulser:
                if self.auto_defense_pulser == 'False':
                    self.pulse_array_pulser.append( pulse )
                    # for saving the initial pulse_array_pulser without increments
                    # deepcopy helps to create a TRULY NEW array and not a link to the object
                    self.pulse_array_init_pulser = deepcopy(self.pulse_array_pulser)
                elif self.auto_defense_pulser == 'True':
                    if channel == 'AMP_ON' or channel == 'LNA_PROTECT':
                        assert( 1 == 2), 'In auto_defense mode AMP_ON and LNA_PROTECT pulses are set automatically'
                    else:
                        self.pulse_array_pulser.append( pulse )
                        # for saving the initial pulse_array_pulser without increments
                        # deepcopy helps to create a TRULY NEW array and not a link to the object
                        self.pulse_array_init_pulser = deepcopy(self.pulse_array_pulser)
                else:
                    assert(1 == 2), 'Incorrect auto_defense setting'
            else:
                assert (1 == 2), 'Incorrect channel name'

    def pulser_redefine_start(self, *, name, start):
        """
        A function for redefining start of the specified pulse.
        pulser_redefine_start(name = 'P0', start = '100 ns') changes start of the 'P0' pulse to 100 ns.
        The main purpose of the function is non-uniform sampling / 2D experimental scripts

        def func(*, name1, name2): defines a function without default values of key arguments
        """

        if self.test_flag != 'test':
            names_list = [name] if isinstance(name, str) else name
            starts_list = [start] if isinstance(start, str) else start

            for name, d_start in zip(names_list, starts_list):

                temp_start = d_start.split(" ")
                if len(temp_start) < 2 or temp_start[1] not in self.timebase_dict:
                    continue
                
                time_grid = self._pulser_name_grid(name)
                coef = self.timebase_dict[temp_start[1]]
                p_start_raw = coef * float(temp_start[0])
                p_start = self.round_to_closest(p_start_raw, time_grid)

                if p_start != p_start_raw:
                    general.message(f"Pulse Start of {p_start_raw} is not divisible by {time_grid}. The closest available {p_start} ns is used")


                for i, pulse in enumerate(self.pulse_array_pulser):
                    if pulse['name'] == name:
                        if pulse['channel'] == 'TRIGGER_AWG':
                            new_val = f"{self.round_to_closest(p_start - self.trigger_awg_shift, time_grid)} ns"
                        else:
                            new_val = f"{p_start} ns"
                        if pulse['channel'] == 'TRIGGER_AWG' and \
                           self._sub_tick_residue(new_val) != self._sub_tick_residue(pulse['start']):
                            # sub-tick padding in the DAC buffer changed ->
                            # force a buffer rebuild on the next awg_update()
                            self.shift_count_awg = 1
                        pulse['start'] = new_val
                        self.shift_count_pulser = 1

                        if pulse['channel'] == 'TRIGGER_AWG' and i > 0:
                            self.pulse_array_pulser[i-1]['start'] = f"{p_start} ns"

        elif self.test_flag == 'test':
            
            names_list = [name] if isinstance(name, str) else name
            starts_list = [start] if isinstance(start, str) else start

            for name, d_start in zip(names_list, starts_list):
                assert( name in self.pulse_name_array_pulser ), 'Pulse with the specified name is not defined'

                temp_start = d_start.split(" ")
                if len(temp_start) < 2 or temp_start[1] not in self.timebase_dict:
                    assert( 1 == 2 ), 'Incorrect time dimension (s, ms, us, ns)'
                
                time_grid = self._pulser_name_grid(name)
                coef = self.timebase_dict[temp_start[1]]
                p_start_raw = coef * float(temp_start[0])
                p_start = self.round_to_closest(p_start_raw, time_grid)

                if p_start != p_start_raw:
                    general.message(f"Pulse Start of {p_start_raw} is not divisible by {time_grid}. The closest available Pulse Start {p_start} ns is used")

                assert(round(remainder(p_start, time_grid), 2) == 0), f'Pulse Start should be divisible by {time_grid}'
                assert(p_start >= 0), 'Pulse Start is a negative number'

                for i, pulse in enumerate(self.pulse_array_pulser):
                    if pulse['name'] == name:
                        if pulse['channel'] == 'TRIGGER_AWG':
                            new_val = f"{self.round_to_closest(p_start - self.trigger_awg_shift, time_grid)} ns"
                        else:
                            new_val = f"{p_start} ns"
                        if pulse['channel'] == 'TRIGGER_AWG' and \
                           self._sub_tick_residue(new_val) != self._sub_tick_residue(pulse['start']):
                            # sub-tick padding in the DAC buffer changed ->
                            # force a buffer rebuild on the next awg_update()
                            self.shift_count_awg = 1
                        pulse['start'] = new_val
                        self.shift_count_pulser = 1

                        if pulse['channel'] == 'TRIGGER_AWG' and i > 0:
                            self.pulse_array_pulser[i-1]['start'] = f"{p_start} ns"

    def pulser_redefine_delta_start(self, *, name, delta_start):
        """
        A function for redefining delta_start of the specified pulse.
        pulser_redefine_delta_start(name = 'P0', delta_start = '10 ns') changes delta_start of the 'P0' pulse to 10 ns.
        The main purpose of the function is non-uniform sampling.

        def func(*, name1, name2): defines a function without default values of key arguments
        """

        if self.test_flag != 'test':
            names_list = [name] if isinstance(name, str) else name
            delta_starts_list = [delta_start] if isinstance(delta_start, str) else delta_start

            for name, d_start in zip(names_list, delta_starts_list):

                temp_delta_start = d_start.split(" ")
                if len(temp_delta_start) < 2 or temp_delta_start[1] not in self.timebase_dict:
                    continue
                
                time_grid = self._pulser_name_grid(name)
                coef = self.timebase_dict[temp_delta_start[1]]
                p_delta_start_raw = coef * float(temp_delta_start[0])
                p_delta_start = self.round_to_closest(p_delta_start_raw, time_grid)

                if p_delta_start != p_delta_start_raw:
                    general.message(f"Pulse Delta Start of {p_delta_start_raw} is not divisible by {time_grid}. The closest available Pulse Delta Start {p_delta_start} ns is used")


                for i, pulse in enumerate(self.pulse_array_pulser):
                    if pulse['name'] == name:
                        new_val = f"{p_delta_start} ns"
                        pulse['delta_start'] = new_val
                        self.shift_count_pulser = 1

                        if pulse['channel'] == 'TRIGGER_AWG' and i > 0:
                            self.pulse_array_pulser[i-1]['delta_start'] = new_val

        elif self.test_flag == 'test':
            
            names_list = [name] if isinstance(name, str) else name
            delta_starts_list = [delta_start] if isinstance(delta_start, str) else delta_start

            for name, d_start in zip(names_list, delta_starts_list):
                assert( name in self.pulse_name_array_pulser ), 'Pulse with the specified name is not defined'

                temp_delta_start = d_start.split(" ")
                if len(temp_delta_start) < 2 or temp_delta_start[1] not in self.timebase_dict:
                    assert( 1 == 2 ), 'Incorrect time dimension (s, ms, us, ns)'

                time_grid = self._pulser_name_grid(name)
                coef = self.timebase_dict[temp_delta_start[1]]
                p_delta_start_raw = coef * float(temp_delta_start[0])
                p_delta_start = self.round_to_closest(p_delta_start_raw, time_grid)

                if p_delta_start != p_delta_start_raw:
                    general.message(f"Pulse Delta Start of {p_delta_start_raw} is not divisible by {time_grid}. The closest available Pulse Delta Start {p_delta_start} ns is used")

                assert(round(remainder(p_delta_start, time_grid), 2) == 0), f'Pulse Delta Start should be divisible by {time_grid}'
                assert(p_delta_start >= 0), 'Pulse Delta Start is a negative number'

                for i, pulse in enumerate(self.pulse_array_pulser):
                    if pulse['name'] == name:
                        new_val = f"{p_delta_start} ns"
                        pulse['delta_start'] = new_val
                        self.shift_count_pulser = 1

                        if pulse['channel'] == 'TRIGGER_AWG' and i > 0:
                            self.pulse_array_pulser[i-1]['delta_start'] = new_val

    def pulser_redefine_length_increment(self, *, name, length_increment):
        """
        A function for redefining length_increment of the specified pulse.
        pulser_redefine_length_increment(name = 'P0', length_increment = '10 ns') changes length_increment of the 'P0' pulse to '10 ns'.
        The main purpose of the function is non-uniform sampling.

        def func(*, name1, name2): defines a function without default values of key arguments
        """

        if self.test_flag != 'test':
            names_list = [name] if isinstance(name, str) else name
            len_increments_list = [length_increment] if isinstance(length_increment, str) else length_increment

            for name, l_inc in zip(names_list, len_increments_list):

                temp_length_increment = l_inc.split(" ")
                if len(temp_length_increment) < 2 or temp_length_increment[1] not in self.timebase_dict:
                    continue
                
                time_grid = self._pulser_name_grid(name, move = False)
                coef = self.timebase_dict[temp_length_increment[1]]
                p_length_increment_raw = coef * float(temp_length_increment[0])
                p_length_increment = self.round_to_closest(p_length_increment_raw, time_grid)

                if p_length_increment != p_length_increment_raw:
                    general.message(f"Pulse Length Increment of {p_length_increment_raw} is not divisible by {time_grid}. The closest available Pulse length Increment of {p_length_increment} ns is used")


                for i, pulse in enumerate(self.pulse_array_pulser):
                    if pulse['name'] == name:
                        new_val = f"{p_length_increment} ns"
                        pulse['length_increment'] = new_val
                        self.increment_count_pulser = 1

                        if pulse['channel'] == 'TRIGGER_AWG' and i > 0:
                            self.pulse_array_pulser[i-1]['length_increment'] = new_val

        elif self.test_flag == 'test':
            
            names_list = [name] if isinstance(name, str) else name
            len_increments_list = [length_increment] if isinstance(length_increment, str) else length_increment

            for name, l_inc in zip(names_list, len_increments_list):
                assert( name in self.pulse_name_array_pulser ), 'Pulse with the specified name is not defined'

                temp_length_increment = l_inc.split(" ")
                if len(temp_length_increment) < 2 or temp_length_increment[1] not in self.timebase_dict:
                    assert( 1 == 2 ), 'Incorrect time dimension (s, ms, us, ns)'
                
                time_grid = self._pulser_name_grid(name, move = False)
                coef = self.timebase_dict[temp_length_increment[1]]
                p_length_increment_raw = coef * float(temp_length_increment[0])
                p_length_increment = self.round_to_closest(p_length_increment_raw, time_grid)

                if p_length_increment != p_length_increment_raw:
                    general.message(f"Pulse Length Increment of {p_length_increment_raw} is not divisible by {time_grid}. The closest available Pulse length Increment of {p_length_increment} ns is used")

                assert(round(remainder(p_length_increment, time_grid), 2) == 0), f'Pulse Length Increment should be divisible by {time_grid}'
                assert (p_length_increment >= 0 and p_length_increment < self.max_pulse_length_pulser), 'Pulse Length Increment is longer than maximum available length or negative'
                assert(p_length_increment >= 0), 'Pulse Length Increment is a negative number'

                for i, pulse in enumerate(self.pulse_array_pulser):
                    if pulse['name'] == name:
                        new_val = f"{p_length_increment} ns"
                        pulse['length_increment'] = new_val
                        self.increment_count_pulser = 1

                        if pulse['channel'] == 'TRIGGER_AWG' and i > 0:
                            self.pulse_array_pulser[i-1]['length_increment'] = new_val

    def pulser_next_phase(self):
        """
        A function for phase cycling. It works using phase_list decleared in pulser_pulse():
        phase_list = ['-y', '+x', '-x', '+x']
        self.current_phase_index_pulser is an iterator of the current phase
        functions pulser_shift() and pulser_increment() reset the iterator

        after calling pulser_next_phase() the next phase is taken from phase_list and a 
        corresponding trigger pulse is added to self.pulse_array_pulser

        the length of all phase lists specified for different MW pulses has to be the same
        
        the function also immediately sends intructions to pulse blaster as
        a function pulser_update() does.
        """
        # Defend against pulse sequences without any MW pulses: phase
        # cycling only makes sense for MW pulses. With none, phase_array_length_pulser
        # is empty and every self.phase_array_length_pulser[0] look-up below
        # (and the later one in digitizer_get_curve) would raise
        # "list index out of range". We test the pulse array itself rather than
        # phase_array_length_pulser, because in test mode the DETECTION pulse
        # also appends to that list (so it is not a reliable "has MW pulses" flag).
        if not any( p['channel'] == 'MW' for p in self.pulse_array_pulser ):
            raise ValueError('No MW pulses are defined; nothing to phase cycle. '
                'Please add at least one MW pulse with a non-zero length.')

        if self.test_flag != 'test':
            # deleting old phase switch pulses from self.pulse_array_pulser
            # before adding new ones
            self.pulse_array_pulser = [
                p for p in self.pulse_array_pulser
                if p['channel'] not in ('-X', '+Y')
            ]

            self.phase_pulses_pulser = 0
            # adding phase switch pulses
            for index, element in enumerate(self.pulse_array_pulser):            
                if (len(list(element['phase_list'])) != 0) and (element['channel'] != 'DETECTION'):
                    if element['phase_list'][self.current_phase_index_pulser] == '+x':
                        #pass
                        # 21-08-2021; Correction of non updating case for ['-x', '+x']
                        if self.phase_array_length_pulser[0] == 1:
                            pass
                        else:
                            self.reset_count_pulser = 0

                    elif element['phase_list'][self.current_phase_index_pulser] == '-x':
                        name = element['name'] + '_ph_seq-x'
                        # taking into account delays of phase switching
                        start = self.change_pulse_settings_pulser(element['start'], -self.switch_phase_delay_pulser)
                        length = self.change_pulse_settings_pulser(element['length'], self.phase_delay_pulser + self.switch_phase_delay_pulser)

                        self.pulse_array_pulser.append({'name': name, 'channel': '-X', 'start': start, \
                            'length': length, 'delta_start' : '0 ns', 'length_increment': '0 ns', 'phase_list': []})
                        
                        if self.phase_array_length_pulser[0] == 1:
                            pass
                        else:
                            self.reset_count_pulser = 0

                        self.phase_pulses_pulser += 1

                    elif element['phase_list'][self.current_phase_index_pulser] == '+y':
                        name = element['name'] + '_ph_seq+y'
                        # taking into account delays of phase switching
                        start = self.change_pulse_settings_pulser(element['start'], -self.switch_phase_delay_pulser)
                        length = self.change_pulse_settings_pulser(element['length'], self.phase_delay_pulser + self.switch_phase_delay_pulser)

                        self.pulse_array_pulser.append({'name': name, 'channel': '+Y', 'start': start, \
                            'length': length, 'delta_start' : '0 ns', 'length_increment': '0 ns', 'phase_list': []})

                        if self.phase_array_length_pulser[0] == 1:
                            pass
                        else:
                            self.reset_count_pulser = 0

                        self.phase_pulses_pulser += 1

                    elif element['phase_list'][self.current_phase_index_pulser] == '-y':
                        name = element['name'] + '_ph_seq-y'
                        # taking into account delays of phase switching
                        start = self.change_pulse_settings_pulser(element['start'], -self.switch_phase_delay_pulser)
                        length = self.change_pulse_settings_pulser(element['length'], self.phase_delay_pulser + self.switch_phase_delay_pulser)

                        # -Y for Mikran bridge is simutaneously turned on -X; +Y
                        # that is why there is no -Y channel
                        self.pulse_array_pulser.append({'name': name, 'channel': '-X', 'start': start, \
                            'length': length, 'delta_start' : '0 ns', 'length_increment': '0 ns', 'phase_list': []})
                        self.pulse_array_pulser.append({'name': name, 'channel': '+Y', 'start': start, \
                            'length': length, 'delta_start' : '0 ns', 'length_increment': '0 ns', 'phase_list': []})

                        if self.phase_array_length_pulser[0] == 1:
                            pass
                        else:
                            self.reset_count_pulser = 0

                        self.phase_pulses_pulser += 2

            if self.phase_array_length_pulser[0] == 1:
                pass
            else:
                self.current_phase_index_pulser += 1

            self.pulser_update()

        elif self.test_flag == 'test':

            # check that the length is equal (compare all elements in self.phase_array_length_pulser)
            gr = groupby(self.phase_array_length_pulser)
            if (next(gr, True) and not next(gr, False)) == False:
                assert(1 == 2), 'Phase sequence does not have equal length'

            self.pulse_array_pulser = [
                p for p in self.pulse_array_pulser
                if p['channel'] not in ('-X', '+Y')
            ]

            self.phase_pulses_pulser = 0
            for index, element in enumerate(self.pulse_array_pulser):
                if (len(list(element['phase_list'])) != 0) and (element['channel'] != 'DETECTION'):
                    if element['phase_list'][self.current_phase_index_pulser] == '+x':
                        #pass
                        # 21-08-2021; Correction of non updating case for ['-x', '+x']
                        if self.phase_array_length_pulser[0] == 1:
                            pass
                        else:
                            self.reset_count_pulser = 0

                    elif element['phase_list'][self.current_phase_index_pulser] == '-x':
                        name = element['name'] + '_ph_seq-x'
                        # taking into account delays
                        start = self.change_pulse_settings_pulser(element['start'], -self.switch_phase_delay_pulser)
                        length = self.change_pulse_settings_pulser(element['length'], self.phase_delay_pulser + self.switch_phase_delay_pulser)

                        self.pulse_array_pulser.append({'name': name, 'channel': '-X', 'start': start, \
                            'length': length, 'delta_start' : '0 ns', 'length_increment': '0 ns', 'phase_list': []})

                        # check that we still have a next phase to switch
                        if self.phase_array_length_pulser[0] == 1:
                            pass
                        else:
                            self.reset_count_pulser = 0
                        self.phase_pulses_pulser += 1

                    elif element['phase_list'][self.current_phase_index_pulser] == '+y':
                        name = element['name'] + '_ph_seq+y'
                        # taking into account delays
                        start = self.change_pulse_settings_pulser(element['start'], -self.switch_phase_delay_pulser)
                        length = self.change_pulse_settings_pulser(element['length'], self.phase_delay_pulser + self.switch_phase_delay_pulser)

                        self.pulse_array_pulser.append({'name': name, 'channel': '+Y', 'start': start, \
                            'length': length, 'delta_start' : '0 ns', 'length_increment': '0 ns', 'phase_list': []})

                        # check that we still have a next phase to switch
                        if self.phase_array_length_pulser[0] == 1:
                            pass
                        else:
                            self.reset_count_pulser = 0
                        self.phase_pulses_pulser += 1

                    elif element['phase_list'][self.current_phase_index_pulser] == '-y':
                        name = element['name'] + '_ph_seq-y'
                        # taking into account delays
                        start = self.change_pulse_settings_pulser(element['start'], -self.switch_phase_delay_pulser)
                        length = self.change_pulse_settings_pulser(element['length'], self.phase_delay_pulser + self.switch_phase_delay_pulser)

                        # -Y for Mikran bridge is simutaneously turned on -X; +Y
                        # that is why there is no -Y channel
                        self.pulse_array_pulser.append({'name': name, 'channel': '-X', 'start': start, \
                            'length': length, 'delta_start' : '0 ns', 'length_increment': '0 ns', 'phase_list': []})
                        self.pulse_array_pulser.append({'name': name, 'channel': '+Y', 'start': start, \
                            'length': length, 'delta_start' : '0 ns', 'length_increment': '0 ns', 'phase_list': []})

                        # check that we still have a next phase to switch
                        if self.phase_array_length_pulser[0] == 1:
                            pass
                        else:
                            self.reset_count_pulser = 0
                        self.phase_pulses_pulser += 2

                    else:
                        assert( 1 == 2 ), 'Incorrect phase name (+x, -x, +y, -y)'
                else:
                    pass
            
            if self.phase_array_length_pulser[0] == 1:
                pass
            else:
                self.current_phase_index_pulser += 1

            self.pulser_update()

    def _rep_time_ns(self):
        """
        Parse self.rep_rate_pulser[0] into ns and round to 3.2 ns grid.
        Cached; invalidated whenever pulser_repetition_rate sets a new rate.
        """
        if self._rep_time_cache is not None:
            return self._rep_time_cache
        s = self.rep_rate_pulser[0]
        suffix = s[-3:]
        if suffix == ' Hz':
            rep_time = int(1000000000 / float(s[:-3]))
        elif suffix == 'kHz':
            rep_time = int(1000000 / float(s[:-4]))
        elif suffix == 'MHz':
            rep_time = int(1000 / float(s[:-4]))
        else:
            assert(1 == 2), "Incorrect repetition rate dimension (Hz, kHz, MHz)"
        rep_time = self.round_to_closest(rep_time, 3.2)
        self._rep_time_cache = rep_time
        return rep_time

    def _stream_buffer_kb_for(self, rep_time, adc_window):
        """
        Stream buffer size (streamBufSizeKb, in KB) for a given rep_time (ns)
        and adc_window (pulser counts). This is the single source of truth for
        the rep-rate/window -> buffer mapping: the exact hardcoded variants used
        by pulser_repetition_rate, computed deterministically so the value never
        depends on the previous state of exam_adc.ini.
        """
        if rep_time > 20408163:          # slow repetition (< ~49 Hz)
            if adc_window <= 256:
                return 128
            elif adc_window <= 511:
                return 256
            elif adc_window <= 1022:
                return 512
            else:
                # Previously unhandled (slow rep + window > ~3270 ns): the old
                # code left the ini untouched. Pin it to the 1024 baseline so
                # the buffer is always defined.
                return 1024
        else:                            # faster repetition
            if adc_window < 1000:
                return 1024
            else:
                return 4096

    def _set_stream_buffer_kb(self, kb):
        """
        Set streamBufSizeKb without changing other INI settings.
        Test mode derives the buffer size without writing the shared file.
        """
        if self.test_flag == 'test':
            return
        self.change_three_ini_files('exam_adc.ini', 'streamBufSizeKb = ', str(kb))

    def pulser_update(self):
        """
        A function that write instructions to PB.
        Repetition rate is taking into account by adding a last pulse with delay.
        Currently, all pulses are cycled using BRANCH.
        """
        if self.test_flag != 'test':
            if not (self.reset_count_pulser == 0 or self.shift_count_pulser == 1
                    or self.increment_count_pulser == 1 or self.rep_rate_count_pulser == 1):
                return

            rep_time = self._rep_time_ns()

            to_spinapi = self.split_into_parts_pulser(self.pulse_array_pulser, rep_time)
            to_spinapi2 = np.array(to_spinapi, dtype=np.int64)
            if self.awg_pulses_pulser == 1 and self.synt2_line_pulser:
                # SYNT2 line on for the whole sequence (AWG path on SYNT1), off in the SYNT2 windows
                to_spinapi2[:-1, 0] ^= 2**self.channel_dict_pulser['SYNT2']
            self.gen_GIM_words(to_spinapi2)  # Создает главный буфер

            if self.nIP_NoKeeper_brd != self.nIP_No_brd:
                if self.awg_pulses_pulser == 1:
                    self.write_data_DAC(self.nIP_No_brd)
                self.write_data_GIM_brd()
                self.nIP_NoKeeper_brd = self.nIP_No_brd

            # Run GIM at the begining of the experiment
            if self.nIP_No_brd == 0 and self.start == 0:
                self.nIP_No_brd += 1
                self.start_brd()
                self.start = 1
                self._t_last_switch = time.monotonic()
            else:
                # Wait for the switch-complete bit with a timeout.
                # The current pack runs for gimSum_brd triggers at rep_time
                # each, so the bit cannot be set before roughly
                # _t_last_switch + that cadence: sleep in coarse chunks while
                # far from that instant (yields CPU/GIL), busy-poll the tail
                # so the exit latency is one driver call, not a sleep quantum.
                deadline = time.monotonic() + _GIM_SWCOMP_TIMEOUT_S
                try:
                    _pack_s = self.gimSum_brd * self._rep_time_ns() / 1e9
                except Exception:
                    _pack_s = 0.0
                _target = getattr(self, '_t_last_switch', 0.0) + _pack_s
                while self.getGIM_swComp_GIM_status() != 1:
                    now = time.monotonic()
                    if now > deadline:
                        raise TimeoutError(
                            f"GIM switch did not complete within {_GIM_SWCOMP_TIMEOUT_S}s "
                            f"(nIP_No_brd={self.nIP_No_brd})"
                        )
                    remaining = _target - now
                    if remaining > _GIM_BUSY_TAIL_S:
                        time.sleep(min(remaining - _GIM_BUSY_TAIL_S, 0.001))
                    elif remaining < -_GIM_ESTIMATE_SLACK_S:
                        time.sleep(_GIM_SWCOMP_POLL_S)
                self._t_last_switch = time.monotonic()
                self.nIP_No_brd += 1

            self.reset_count_pulser = 1
            self.shift_count_pulser = 0
            self.increment_count_pulser = 0
            self.rep_rate_count_pulser = 0

        elif self.test_flag == 'test':
            if not (self.reset_count_pulser == 0 or self.shift_count_pulser == 1
                    or self.increment_count_pulser == 1 or self.rep_rate_count_pulser == 1):
                return

            rep_time = self._rep_time_ns()

            to_spinapi = self.split_into_parts_pulser(self.pulse_array_pulser, rep_time)
            to_spinapi2 = np.array(to_spinapi, dtype=np.int64)

            if self.awg_pulses_pulser == 1 and self.synt2_line_pulser:
                # SYNT2 line on for the whole sequence (AWG path on SYNT1), off in the SYNT2 windows
                to_spinapi2[:-1, 0] ^= 2**self.channel_dict_pulser['SYNT2']
            self.gen_GIM_words(to_spinapi2)  # Создает главный буфер

            if self.awg_pulses_pulser == 1:
                self.awg_update()
                self.write_data_DAC(0)

            self.reset_count_pulser = 1
            self.shift_count_pulser = 0
            self.increment_count_pulser = 0
            self.rep_rate_count_pulser = 0

    def pulser_repetition_rate(self, *r_rate):
        """
        A function to get or set repetition rate.
        !!!! BEFORE PULSER_OPEN() !!!!
        """
        if self.test_flag != 'test':
            if  len(r_rate) == 1:
                self.rep_rate_pulser = r_rate
                self._rep_time_cache = None

                rep_time = self._rep_time_ns()

                # Set the stream buffer to the size this rep-rate + window
                # requires, absolutely (idempotent: correct regardless of the
                # value any previous run left in exam_adc.ini).
                self._set_stream_buffer_kb(
                    self._stream_buffer_kb_for(rep_time, self.adc_window) )

                self.rep_rate_count_pulser = 1

            elif len(r_rate) == 0:
                return self.rep_rate_pulser[0]

        elif self.test_flag == 'test':
            if  len(r_rate) == 1:
                self.rep_rate_pulser = r_rate
                self._rep_time_cache = None
                # In test mode the shared ini is left untouched; the buffer size
                # is derived deterministically at pulser_open (see below) from
                # this rep-rate and the current adc_window.
                self.rep_rate_count_pulser = 1
            elif len(r_rate) == 0:
                return self.rep_rate_pulser[0]

    def pulser_shift(self, *pulses):
        """
        A function to shift the start of the pulses.
        The function directly affects the pulse_array_pulser.
        """
        if self.test_flag != 'test':
            if len(pulses) == 0:
                i = 0
                while i < len( self.pulse_array_pulser ):
                    if float( self.pulse_array_pulser[i]['delta_start'][:-3] ) == 0:
                        pass
                    else:
                        # convertion to ns
                        temp = self.pulse_array_pulser[i]['delta_start'].split(' ')
                        if temp[1] in self.timebase_dict:
                            flag = self.timebase_dict[temp[1]]
                            d_start = float((temp[0]))*flag
                        else:
                            pass

                        temp2 = self.pulse_array_pulser[i]['start'].split(' ')
                        if temp2[1] in self.timebase_dict:
                            flag2 = self.timebase_dict[temp2[1]]
                            st = float((temp2[0]))*flag2
                        else:
                            pass
                                
                        time_grid = self.awg_grid_ns if self.pulse_array_pulser[i]['channel'] in ('TRIGGER_AWG', 'AWG', 'DETECTION') else self.timebase_pulser
                        new_val = str( self.round_to_closest(st + d_start, time_grid) ) + ' ns'
                        if self.pulse_array_pulser[i]['channel'] == 'TRIGGER_AWG' and \
                           self._sub_tick_residue(new_val) != self._sub_tick_residue(self.pulse_array_pulser[i]['start']):
                            # sub-tick padding in the DAC buffer changed ->
                            # force a buffer rebuild on the next awg_update()
                            self.shift_count_awg = 1
                        self.pulse_array_pulser[i]['start'] = new_val
 
                    i += 1

                self.shift_count_pulser = 1
                self.current_phase_index_pulser = 0

            else:
                set_from_list = set(pulses)
                for element in set_from_list:
                    if element in self.pulse_name_array_pulser:
                        pulse_index =  self.pulse_name_array_pulser.index(element)

                        if float( self.pulse_array_pulser[pulse_index]['delta_start'][:-3] ) == 0:
                            pass
                        else:
                            # convertion to ns
                            temp = self.pulse_array_pulser[pulse_index]['delta_start'].split(' ')
                            if temp[1] in self.timebase_dict:
                                flag = self.timebase_dict[temp[1]]
                                d_start = float((temp[0]))*flag
                            else:
                                pass

                            temp2 = self.pulse_array_pulser[pulse_index]['start'].split(' ')
                            if temp2[1] in self.timebase_dict:
                                flag2 = self.timebase_dict[temp2[1]]
                                st = float((temp2[0]))*flag2
                            else:
                                pass
                                    
                            time_grid = self.awg_grid_ns if self.pulse_array_pulser[pulse_index]['channel'] in ('TRIGGER_AWG', 'AWG', 'DETECTION') else self.timebase_pulser
                            new_val = str( self.round_to_closest(st + d_start, time_grid) ) + ' ns'
                            if self.pulse_array_pulser[pulse_index]['channel'] == 'TRIGGER_AWG' and \
                               self._sub_tick_residue(new_val) != self._sub_tick_residue(self.pulse_array_pulser[pulse_index]['start']):
                                # sub-tick padding changed -> rebuild the DAC
                                # buffer on the next awg_update()
                                self.shift_count_awg = 1
                            self.pulse_array_pulser[pulse_index]['start'] = new_val

                        self.shift_count_pulser = 1
                        self.current_phase_index_pulser = 0

        elif self.test_flag == 'test':
            if len(pulses) == 0:
                i = 0
                while i < len( self.pulse_array_pulser ):
                    if float( self.pulse_array_pulser[i]['delta_start'][:-3] ) == 0:
                        pass
                    else:
                        # convertion to ns
                        temp = self.pulse_array_pulser[i]['delta_start'].split(' ')
                        if temp[1] in self.timebase_dict:
                            flag = self.timebase_dict[temp[1]]
                            d_start = float((temp[0]))*flag
                        else:
                            assert(1 == 2), "Incorrect time dimension (ns, us, ms, s)"

                        temp2 = self.pulse_array_pulser[i]['start'].split(' ')
                        if temp2[1] in self.timebase_dict:
                            flag2 = self.timebase_dict[temp2[1]]
                            st = float((temp2[0]))*flag2
                        else:
                            assert(1 == 2), "Incorrect time dimension (ns, us, ms, s)"
                                
                        time_grid = self.awg_grid_ns if self.pulse_array_pulser[i]['channel'] in ('TRIGGER_AWG', 'AWG', 'DETECTION') else self.timebase_pulser
                        new_val = str( self.round_to_closest(st + d_start, time_grid) ) + ' ns'
                        if self.pulse_array_pulser[i]['channel'] == 'TRIGGER_AWG' and \
                           self._sub_tick_residue(new_val) != self._sub_tick_residue(self.pulse_array_pulser[i]['start']):
                            # sub-tick padding in the DAC buffer changed ->
                            # force a buffer rebuild on the next awg_update()
                            self.shift_count_awg = 1
                        self.pulse_array_pulser[i]['start'] = new_val

                    i += 1

                self.shift_count_pulser = 1
                self.current_phase_index_pulser = 0

            else:
                set_from_list = set(pulses)
                for element in set_from_list:
                    if element in self.pulse_name_array_pulser:
                        pulse_index =  self.pulse_name_array_pulser.index(element)

                        if float( self.pulse_array_pulser[pulse_index]['delta_start'][:-3] ) == 0:
                            pass
                        else:
                            # convertion to ns
                            temp = self.pulse_array_pulser[pulse_index]['delta_start'].split(' ')
                            if temp[1] in self.timebase_dict:
                                flag = self.timebase_dict[temp[1]]
                                d_start = float((temp[0]))*flag
                            else:
                                assert(1 == 2), "Incorrect time dimension (ns, us, ms, s)"
                            

                            temp2 = self.pulse_array_pulser[pulse_index]['start'].split(' ')
                            if temp2[1] in self.timebase_dict:
                                flag2 = self.timebase_dict[temp2[1]]
                                st = float((temp2[0]))*flag2
                            else:
                                assert(1 == 2), "Incorrect time dimension (ns, us, ms, s)"
                                    
                            time_grid = self.awg_grid_ns if self.pulse_array_pulser[pulse_index]['channel'] in ('TRIGGER_AWG', 'AWG', 'DETECTION') else self.timebase_pulser
                            new_val = str( self.round_to_closest(st + d_start, time_grid) ) + ' ns'
                            if self.pulse_array_pulser[pulse_index]['channel'] == 'TRIGGER_AWG' and \
                               self._sub_tick_residue(new_val) != self._sub_tick_residue(self.pulse_array_pulser[pulse_index]['start']):
                                # sub-tick padding changed -> rebuild the DAC
                                # buffer on the next awg_update()
                                self.shift_count_awg = 1
                            self.pulse_array_pulser[pulse_index]['start'] = new_val

                        self.shift_count_pulser = 1
                        self.current_phase_index_pulser = 0

                    else:
                        assert(1 == 2), "There is no pulse with the specified name"

    def pulser_increment(self, *pulses):
        """
        A function to increment the length of the pulses.
        The function directly affects the pulse_array_pulser.
        """
        if self.test_flag != 'test':
            if len(pulses) == 0:
                i = 0
                while i < len( self.pulse_array_pulser ):
                    if float( self.pulse_array_pulser[i]['length_increment'][:-3] ) == 0:
                        pass
                    else:
                        # convertion to ns
                        temp = self.pulse_array_pulser[i]['length_increment'].split(' ')
                        if temp[1] in self.timebase_dict:
                            flag = self.timebase_dict[temp[1]]
                            d_length = (float(temp[0]))*flag
                        else:
                            pass

                        temp2 = self.pulse_array_pulser[i]['length'].split(' ')
                        if temp2[1] in self.timebase_dict:
                            flag2 = self.timebase_dict[temp2[1]]
                            leng = (float(temp2[0]))*flag2
                        else:
                            pass

                        self.pulse_array_pulser[i]['length'] = str( leng + d_length ) + ' ns'
 
                    i += 1

                self.increment_count_pulser = 1
                self.current_phase_index_pulser = 0

            else:
                set_from_list = set(pulses)
                for element in set_from_list:
                    if element in self.pulse_name_array_pulser:
                        pulse_index = self.pulse_name_array_pulser.index(element)

                        if float( self.pulse_array_pulser[pulse_index]['length_increment'][:-3] ) == 0:
                            pass
                        else:
                            # convertion to ns
                            temp = self.pulse_array_pulser[pulse_index]['length_increment'].split(' ')
                            if temp[1] in self.timebase_dict:
                                flag = self.timebase_dict[temp[1]]
                                d_length = (float(temp[0]))*flag
                            else:
                                pass

                            temp2 = self.pulse_array_pulser[pulse_index]['length'].split(' ')
                            if temp2[1] in self.timebase_dict:
                                flag2 = self.timebase_dict[temp2[1]]
                                leng = (float(temp2[0]))*flag2
                            else:
                                pass
                            
                            self.pulse_array_pulser[pulse_index]['length'] = str( leng + d_length ) + ' ns'

                        self.increment_count_pulser = 1
                        self.current_phase_index_pulser = 0

        elif self.test_flag == 'test':
            if len(pulses) == 0:
                i = 0
                while i < len( self.pulse_array_pulser ):
                    if float( self.pulse_array_pulser[i]['length_increment'][:-3] ) == 0:
                        pass
                    else:
                        # convertion to ns
                        temp = self.pulse_array_pulser[i]['length_increment'].split(' ')
                        if temp[1] in self.timebase_dict:
                            flag = self.timebase_dict[temp[1]]
                            d_length = (float(temp[0]))*flag
                        else:
                            assert(1 == 2), "Incorrect time dimension (ns, us, ms, s)"

                        temp2 = self.pulse_array_pulser[i]['length'].split(' ')
                        if temp2[1] in self.timebase_dict:
                            flag2 = self.timebase_dict[temp2[1]]
                            leng = (float(temp2[0]))*flag2
                        else:
                            assert(1 == 2), "Incorrect time dimension (ns, us, ms, s)"
                        
                        if ( leng + d_length ) <= self.max_pulse_length_pulser:
                            self.pulse_array_pulser[i]['length'] = str( leng + d_length ) + ' ns'
                        else:
                            assert(1 == 2), 'Exceeded maximum pulse length (1900 ns) when increment the pulse'

                    i += 1

                self.increment_count_pulser = 1
                self.current_phase_index_pulser = 0

            else:
                set_from_list = set(pulses)
                for element in set_from_list:
                    if element in self.pulse_name_array_pulser:

                        pulse_index = self.pulse_name_array_pulser.index(element)
                        if float( self.pulse_array_pulser[pulse_index]['length_increment'][:-3] ) == 0:
                            pass
                        else:
                            # convertion to ns
                            temp = self.pulse_array_pulser[pulse_index]['length_increment'].split(' ')
                            if temp[1] in self.timebase_dict:
                                flag = self.timebase_dict[temp[1]]
                                d_length = (float(temp[0]))*flag
                            else:
                                assert(1 == 2), "Incorrect time dimension (ns, us, ms, s)"

                            temp2 = self.pulse_array_pulser[pulse_index]['length'].split(' ')
                            if temp2[1] in self.timebase_dict:
                                flag2 = self.timebase_dict[temp2[1]]
                                leng = (float(temp2[0]))*flag2
                            else:
                                assert(1 == 2), "Incorrect time dimension (ns, us, ms, s)"
                                    
                            if ( leng + d_length ) <= self.max_pulse_length_pulser:
                                self.pulse_array_pulser[pulse_index]['length'] = str( leng + d_length ) + ' ns'
                            else:
                                assert(1 == 2), 'Exceeded maximum pulse length (1900 ns) when increment the pulse'

                        self.increment_count_pulser = 1
                        self.current_phase_index_pulser = 0

                    else:
                        assert(1 == 2), "There is no pulse with the specified name"

    def pulser_pulse_reset(self, *pulses, reset_index = True):
        """
        Reset all pulses to the initial state it was in at the start of the experiment.
        It does not update the pulser, if you want to reset all pulses and and also update 
        the pulser use the function pulser_reset() instead.
        Set reset_index=False to restore pulses between rows of a 2D scan while
        preserving the acquisition index. The default starts a new full scan.
        """
        if self.test_flag != 'test':

            #general.wait('10 ms')
            #self.pulser_stop()
            if reset_index:
                self.nIP_No_brd = 0
                self.nIP_NoKeeper_brd = -1
                self.reset_count_nip = 1
                self.sub_flag = 0
                self.reset_flag = 0
                self.nid_pc_prev = 0
                self.N_IP = 0

            if len(pulses) == 0:
                self.pulse_array_pulser = deepcopy(self.pulse_array_init_pulser)
                self.reset_count_pulser = 0
                self.increment_count_pulser = 0
                self.shift_count_pulser = 0
                self.current_phase_index_pulser = 0

            else:
                set_from_list = set(pulses)
                for element in set_from_list:
                    if element in self.pulse_name_array_pulser:
                        pulse_index = self.pulse_name_array_pulser.index(element)

                        self.pulse_array_pulser[pulse_index]['start'] = self.pulse_array_init_pulser[pulse_index]['start']
                        self.pulse_array_pulser[pulse_index]['length'] = self.pulse_array_init_pulser[pulse_index]['length']

                        self.reset_count_pulser = 0
                        self.increment_count_pulser = 0
                        self.shift_count_pulser = 0
                        self.current_phase_index_pulser = 0

        elif self.test_flag == 'test':

            #self.pulser_stop()
            if reset_index:
                self.nIP_No_brd = 0
                self.nIP_NoKeeper_brd = -1
                self.reset_count_nip = 1
                self.sub_flag = 0
                self.reset_flag = 0
                self.N_IP = 0
                self.nid_pc_prev = 0

            if len(pulses) == 0:
                self.pulse_array_pulser = deepcopy(self.pulse_array_init_pulser)
                self.reset_count_pulser = 0
                self.increment_count_pulser = 0
                self.shift_count_pulser = 0
                self.current_phase_index_pulser = 0
            else:
                set_from_list = set(pulses)
                for element in set_from_list:
                    if element in self.pulse_name_array_pulser:
                        pulse_index = self.pulse_name_array_pulser.index(element)

                        self.pulse_array_pulser[pulse_index]['start'] = self.pulse_array_init_pulser[pulse_index]['start']
                        self.pulse_array_pulser[pulse_index]['length'] = self.pulse_array_init_pulser[pulse_index]['length']

                        self.reset_count_pulser = 0
                        self.increment_count_pulser = 0
                        self.shift_count_pulser = 0
                        self.current_phase_index_pulser = 0
        
    def pulser_visualize(self):
        """
        Function for visualization of pulse sequence.
        There are two possibilities:
        1) Real final instructions with already summed up channel numbers
        2) Individual pulses
        """
        if self.test_flag != 'test':
            rep_rate_pulser = self.rep_rate_pulser[0]
            if rep_rate_pulser[-3:] == ' Hz':
                rep_time = int(1000000000/float(rep_rate_pulser[:-3]))
            elif rep_rate_pulser[-3:] == 'kHz':
                rep_time = int(1000000/float(rep_rate_pulser[:-4]))
            elif rep_rate_pulser[-3:] == 'MHz':
                rep_time = int(1000/float(rep_rate_pulser[:-4]))

            rep_time = self.round_to_closest(rep_time, 3.2)

            # Real final instructions with already summed up channel numbers
            #preparation = self.split_into_parts_pulser( self.pulse_array_pulser, rep_time )
            #visualizer = self.convert_to_bit_pulse_visualizer_final_instructions( np.asarray(preparation[:-1] ))

            # Individual pulses
            visualizer = self.convert_to_bit_pulse_visualizer_pulser( self.pulse_array_pulser )

            #general.plot_1d('Plot XY Test', np.arange(len(to_spinapi)), to_spinapi, label='test data1', timeaxis = 'False')
            general.plot_2d('Pulse Visualizer', np.transpose( visualizer ), \
                start_step = ( (0, 1), (0, 1) ), xname = 'Time',\
                xscale = 'ns', yname = 'Pulse Number', yscale = '', zname = 'channel', zscale = '')

        elif self.test_flag == 'test':
            pass

    def pulser_pulse_list(self):
        """
        Function for saving a pulse list from 
        the script into the
        header of the experimental data
        """
        pulse_list_mod = ''
        for element in self.pulse_array_init_pulser:
            pulse_list_mod = pulse_list_mod + str(element) + '\n'

        return pulse_list_mod
    
    def pulser_clear(self):
        """
        A special function for Pulse Control module
        It clear self.pulse_array_pulser and other status flags
        """
        self.pulse_array_pulser = []
        self.phase_array_length_pulser = []
        self.pulse_name_array_pulser = []
        self.pulse_array_init_pulser = []
        self.rep_rate_pulser = (self.repetition_rate_pulser, )
        self.shift_count_pulser = 0
        self.rep_rate_count_pulser = 0
        self.increment_count_pulser = 0
        self.reset_count_pulser = 0
        self.current_phase_index_pulser = 0
        self.awg_pulses_pulser = 0
        self.phase_pulses_pulser = 0

    def pulser_test_flag(self, flag):
        """
        A special function for Pulse Control module
        It runs TEST mode
        """
        self.test_flag = flag

    def pulser_acquisition_cycle(self, data1, data2, points, phases, adc_window,
                                 acq_cycle=['+x'], lo=None, hi=None):
        """
        v5 slice-only fused finalize. Recomputes the answer for the point-range
        whose nids span [lo, hi] (inclusive). Direct ASSIGN to
        self.answer[i_pt:j_pt] — no accumulation across calls, no zeroing pass
        for multi-scan: the running data_raw[nid] / count_nip[nid] already
        encodes every scan so far.

        v5: normalization and phase-combine are fused into one multiply pass
        per phase straight from the accumulator into the answer memory (no
        full-size float temporary, persistent scratch). Decimation happens
        at accumulate time (dec-summed accumulator, layout locked as
        self._acc_dec when data_raw is allocated), so this function only
        divides the normalization by dec.

        Legacy `data1` / `data2` arguments are accepted (so any external
        caller using v1's signature still works) but ignored; the inputs come
        from self.data_raw / self.count_nip.

        If lo is None the caller (digitizer_get_curve) signals that no buffer
        was processed this call; return (None, None) so the caller skips
        replot. External callers wanting a full recompute should pass
        lo=0, hi=points*phases-1 explicitly.
        """
        if self.test_flag != 'test':

            # Use the decimation the accumulator was allocated with (v5
            # decimate-on-accumulate) — not the current dec_coef, which the
            # user may have changed since the acquisition started.
            dec = int(getattr(self, '_acc_dec', self.dec_coef))
            counts_adc = int(adc_window * 8 / dec)
            counts_adc_full = int(adc_window * 16 // dec)
            total_points = int(points * phases)

            # (Re-)allocate the answer array if its shape / dtype changes.
            if (not hasattr(self, 'answer')
                    or self.answer.shape != (points, counts_adc)
                    or self.answer.dtype != np.complex64):
                self.answer = np.zeros((points, counts_adc), dtype=np.complex64)

            # No new data signal: return None so the caller skips replot
            # (uniform "no new data -> no action" contract with
            # digitizer_get_curve).
            if lo is None:
                return None, None

            # Expand the nid range to phase-cycle boundaries so the answer
            # slice is a whole number of points.
            i_nid = (lo // phases) * phases
            j_nid = min(((hi // phases) + 1) * phases, total_points)
            i_pt = i_nid // phases
            j_pt = j_nid // phases
            n_nid = j_nid - i_nid
            # Point range recomputed by THIS call; read by digitizer_get_curve
            # when the caller asked for a partial (slice-only) return.
            self._touched_pt_range = (i_pt, j_pt)

            counts = self.count_nip[i_nid:j_nid]
            safe_counts = np.where(counts > 0, counts, 1)
            data_2d = self.data_raw[
                i_nid * counts_adc_full:j_nid * counts_adc_full
            ].reshape(n_nid, counts_adc_full)

            # Decimation happened at accumulate time (dec-SUM per group of
            # `dec` consecutive complex samples, see _process_packet_stream);
            # dividing the normalization by dec turns the sum into the boxcar
            # mean, so adc_sens and the 0.4*dec_coef integral scaling stay
            # valid and every sample still contributes (SNR/anti-aliasing
            # exactly as before).
            norm = self.adc_sens / (self.gimSum_brd * phases * dec)
            fac32 = (norm / safe_counts).astype(np.float32)[:, None, None]

            # v5 fused normalize + phase-combine: one multiply pass per
            # phase straight from the (int) accumulator slice into float32
            # [re, im] pairs (the complex64 memory layout of the answer) —
            # no full-size iq temporary and no per-call allocation (the
            # scratch persists and grows on demand). data_raw values are
            # bounded by count_nip * gimSum * 2^13 * dec, so float32
            # arithmetic is exact enough end to end.
            d3 = data_2d.reshape(n_nid, counts_adc, 2)
            n_pts_slice = j_pt - i_pt
            out = self.answer[i_pt:j_pt].view(np.float32).reshape(
                n_pts_slice, counts_adc, 2)

            scr = getattr(self, '_fin_scratch', None)
            if (scr is None or scr.shape[1] != counts_adc
                    or scr.shape[0] < n_pts_slice):
                scr = np.empty((n_pts_slice, counts_adc, 2),
                               dtype=np.float32)
                self._fin_scratch = scr
            tmp = scr[:n_pts_slice]

            for phase_idx, label in enumerate(acq_cycle):
                sub = d3[phase_idx::phases]
                fk = fac32[phase_idx::phases]
                first = phase_idx == 0
                if label in ('+x', '+'):        # s = +1
                    np.multiply(sub, fk, out=out if first else tmp,
                                dtype=np.float32)
                    if not first:
                        out += tmp
                elif label in ('-x', '-'):      # s = -1
                    np.multiply(sub, -fk, out=out if first else tmp,
                                dtype=np.float32)
                    if not first:
                        out += tmp
                elif label in ('+y', '+i'):     # s = +1j: re -= Q, im += I
                    np.multiply(sub, fk, out=tmp, dtype=np.float32)
                    if first:
                        out[..., 0] = -tmp[..., 1]
                        out[..., 1] = tmp[..., 0]
                    else:
                        out[..., 0] -= tmp[..., 1]
                        out[..., 1] += tmp[..., 0]
                elif label in ('-y', '-i'):     # s = -1j: re += Q, im -= I
                    np.multiply(sub, fk, out=tmp, dtype=np.float32)
                    if first:
                        out[..., 0] = tmp[..., 1]
                        out[..., 1] = -tmp[..., 0]
                    else:
                        out[..., 0] += tmp[..., 1]
                        out[..., 1] -= tmp[..., 0]
                else:
                    raise KeyError(f'Unknown acquisition cycle phase: {label}')

            return self.answer.real, self.answer.imag

        elif self.test_flag == 'test':

            phases = len(acq_cycle)

            if self.awg_pulses_pulser == 0:
                rect_p_phase = self.phase_array_length_pulser[0]
                if rect_p_phase == 0:
                    rect_p_phase = 1
                    assert( rect_p_phase == phases ), 'Acquisition cycle and number of phases of RECT MW pulses have incompatible size'
                    rect_p_phase = 0
                elif rect_p_phase != 0:
                    assert( rect_p_phase == phases ), 'Acquisition cycle and number of phases of RECT MW pulses have incompatible size'
            elif self.awg_pulses_pulser == 1:
                awg_p_phase = self.phase_array_length_0_awg[0]
                if awg_p_phase == 0:
                    awg_p_phase = 1
                    assert( awg_p_phase == phases ), 'Acquisition cycle and number of phases of AWG MW pulses have incompatible size'
                    awg_p_phase = 0
                elif awg_p_phase != 0:
                    assert( awg_p_phase == phases ), 'Acquisition cycle and number of phases of AWG MW pulses have incompatible size'

            counts_adc = int( adc_window * 8 / self.dec_coef )

            if self.flag_phase_cycle == 0:
            
                #self.answer = np.empty( ( int( data1.shape[0] / phases), data1.shape[1] ), dtype = np.complex64 )
                self.answer = np.zeros( (points, counts_adc ), dtype = np.int32 )
                self.flag_phase_cycle = 1

            #answer = np.zeros( ( int( data1.shape[0] / phases), data1.shape[1]  ), dtype = np.complex128 ) #+ 1j*np.zeros( ( int( data2.shape[0] / phases), data2.shape[1]  ) ) 
            
            #general.message(self.answer[0:600,:].shape)
            # This function is executed only once in the test mode:    
            #self.nid_pc_prev  - begin = 0
            #self.nid_prev     - end   = -1

            # SLOW
            #for index, element in enumerate(acq_cycle):
            #    if element == '+' or element == '+x':
            #        answer += data1[index::phases] + 1j*data2[index::phases]
            #    elif element == '-' or element == '-x':
            #        answer += -data1[index::phases] - 1j*data2[index::phases]
            #    elif element == '+i' or element == '+y':
            #        answer += 1j*data1[index::phases] - data2[index::phases]
            #    elif element == '-i' or element == '-y':
            #        answer += -1j*data1[index::phases] + data2[index::phases]

            #return (self.answer.real / len(acq_cycle)), (self.answer.imag / len(acq_cycle))
            return self.answer, self.answer

    def pulser_open(self):
        # Each experiment starts with a clean detection sub-tick residual map
        # (pack ids restart at 0 per run). Because only nonzero residues are
        # recorded, a stale entry from a prior fine run on a reused instance
        # would otherwise leak into a later (e.g. coarse) run.
        self.det_residual_by_nid = {}
        self._det_rows_phases = 1
        if self.test_flag != 'test':
            self._board_released = False
            if not insys_status.card_present():
                raise RuntimeError(insys_status.CARD_NOT_FOUND)
            self._status_owner = insys_status.claim(self.path_status_file)
            try:
                result = self.initBrd()
                if result != 2:
                    raise RuntimeError(f'initBrd failed with code {result}. {insys_status.REBOOT_REQUIRED}')
            except BaseException:
                self._recovery_required = True
                insys_status.require_reboot(self._status_owner, self.path_status_file)
                raise
            self._brd_open = True

            for name, args in (('setZero_GIM', ()), ('rst_GIM', ()), ('setSync_GIM', (self.ext_trigger,))):
                result = getattr(self, name)(*args)
                if result != 1:
                    raise RuntimeError(f'{name} failed with code {result}')
            self.nDacChanNum_brd   = self.getDAC_ChanNum() #;print("getDAC_ChanNum:" ,self.nDacChanNum_brd  ) # Функция возвращает количество используемых каналов ЦАП (задается в exam_edac.ini)
            self.nStrmBufSizeb_brd = self.getStrmBufSizeb()
            #print("getStrmBufSizeb:",self.nStrmBufSizeb_brd) # Функция возвращает размер буфера стрима в байтах.
            #general.message( self.nStrmBufSizeb_brd )
            self.brdDataBuf_brd    = (ctypes.c_int * self.nStrmBufSizeb_brd)()
            self.strmBufNum_brd    = self.getStreamBufNum()

        elif self.test_flag == 'test':
            insys_status.ensure_available(self.path_status_file)

            # Derive the buffer size from the current rep-rate + window (the same
            # mapping used to write the ini in real mode) rather than parsing
            # exam_adc.ini, whose streamBufSizeKb is whatever the previous *real*
            # run left there (test-mode runs never write it). This makes the
            # test/preflight buffer match what the live run will actually use, so
            # the "TOO MANY PHASES FOR LIVE MODE" check is correct and no longer
            # depends on run history. Falls back to the file if the rep-rate
            # hasn't been set yet.
            try:
                self.nStrmBufSizeb_brd = self._stream_buffer_kb_for(
                    self._rep_time_ns(), self.adc_window ) * 2**10
            except (AttributeError, IndexError, TypeError):
                file_ini = 'exam_adc.ini'
                file_path = os.path.join(lconf.ROOT_DIR, "libs", file_ini)

                text = open( file_path, encoding='utf-8' ).read()
                lines = text.split('\n')
                self.nStrmBufSizeb_brd = int((lines[1][-4:])) * 2**10

    def pulser_close(self):
        """Release this instance's board; failed cleanup requires a reboot."""
        if self.test_flag == 'test' or not getattr(self, '_status_owner', None):
            return
        if getattr(self, '_recovery_required', False):
            raise RuntimeError(insys_status.REBOOT_REQUIRED)
        if not insys_status.is_owner(self._status_owner, self.path_status_file):
            raise RuntimeError('FPGA belongs to another acquisition; cleanup refused.')
        if not self._brd_open:
            if not self._board_released:
                self._recovery_required = True
                insys_status.require_reboot(self._status_owner, self.path_status_file)
                raise RuntimeError(insys_status.REBOOT_REQUIRED)
            insys_status.release(self._status_owner, self.path_status_file)
            self._status_owner = None
            return

        errors = []
        try:
            self._acq_worker_stop()
        except Exception as exc:
            errors.append(str(exc))
        for name, args, expected in (('setEnable_GIM', (0,), 1), ('setDACEnable_GIM', (0,), 1),
                                     ('setSwitchEn_GIM', (0,), 1), ('closeBrd', (), 2)):
            try:
                result = getattr(self, name)(*args)
                if result != expected:
                    errors.append(f'{name} returned {result}')
            except Exception as exc:
                errors.append(f'{name}: {exc}')
        self._brd_open = False
        if errors:
            self._recovery_required = True
            insys_status.require_reboot(self._status_owner, self.path_status_file)
            raise RuntimeError('; '.join(errors) + '. ' + insys_status.REBOOT_REQUIRED)
        self._board_released = True
        insys_status.release(self._status_owner, self.path_status_file)
        self._status_owner = None

    def pulser_default_synt(self, num, *pulses):
        """
        Source of the AWG path of the ITC microwave bridge. With 1 every AWG pulse
        uses SYNT1: the SYNT2 line is held on for the whole sequence. With 2 the
        listed TRIGGER_AWG pulses use SYNT2: the line is switched off around their
        RECT_AWG gates, e.g. pulser_default_synt(2, 'P3', 'P5')
        """
        if self.test_flag != 'test':
            self.synt_number = num
            self.synt2_pulses_pulser = list(pulses) if num == 2 else []
        elif self.test_flag == 'test':
            assert(num == 1 or num == 2), 'Incorrect synthetizer number'
            assert(num == 1 or len(pulses) > 0), 'Specify the pulses for SYNT2, e.g. pulser_default_synt(2, "P3")'
            assert(num == 2 or len(pulses) == 0), 'Pulses can be specified only for synthetizer 2'
            self.synt_number = num
            self.synt2_pulses_pulser = list(pulses)

    ####################ADC###############################
    def digitizer_name(self):
        answer = 'Insys 2.5 GHz 14 bit ADC'
        return answer

    def _acq_worker_start(self, n_pool=4):
        """(Re)create the buffer pool and worker thread if needed."""
        if (self._acq_worker is not None and self._acq_worker.is_alive()
                and self._acq_pool_bufsize == self.nStrmBufSizeb_brd):
            return
        self._acq_worker_stop()
        self._acq_queue = queue.Queue()
        self._acq_pool = queue.Queue()
        for _ in range(n_pool):
            self._acq_pool.put((ctypes.c_int * self.nStrmBufSizeb_brd)())
        self._acq_pool_bufsize = self.nStrmBufSizeb_brd
        self._acq_error = None
        self._acq_dirty = None
        self._acq_pending = 0
        self._acq_worker = threading.Thread(
            target=self._acq_worker_loop, name='InsysADCProcessing',
            daemon=True)
        self._acq_worker.start()

    def _acq_worker_loop(self):
        """Worker: parse + accumulate + finalize each queued buffer."""
        while True:
            # Capture the queue/pool refs each iteration: _acq_worker_stop may
            # null them out after a bounded join() that returned while we were
            # still mid-item, and dereferencing None here would kill the daemon
            # with an unhandled AttributeError on the teardown path.
            q = self._acq_queue
            if q is None:
                return
            item = q.get()
            if item is None:
                return
            buf, p, ph, adc_window, skip_redundant = item
            try:
                # After an error, keep draining items (returning their
                # buffers) so the main thread never deadlocks on the pool,
                # but stop processing — the error is re-raised there.
                if self._acq_error is None:
                    lo, hi = self.gen_2d_array_from_buffer(
                        np.frombuffer(buf, dtype=np.int32),
                        adc_window, p, ph, 0,
                        skip_redundant=skip_redundant)
                    if lo is not None:
                        self.pulser_acquisition_cycle(
                            None, None, p, ph, adc_window,
                            acq_cycle=self.detection_phase_list,
                            lo=lo, hi=hi)
                        i_pt, j_pt = self._touched_pt_range
                        with self._acq_lock:
                            d = self._acq_dirty
                            self._acq_dirty = (
                                (i_pt, j_pt) if d is None
                                else (min(d[0], i_pt), max(d[1], j_pt)))
            except Exception as exc:
                self._acq_error = exc
            finally:
                pool = self._acq_pool
                if pool is not None:
                    pool.put(buf)
                with self._acq_lock:
                    self._acq_pending -= 1

    def _acq_get_pool_buffer(self):
        """Take a free pool buffer (backpressure if the worker lags),
        raising instead of blocking forever if the worker died."""
        while True:
            try:
                return self._acq_pool.get(timeout=1.0)
            except queue.Empty:
                self._acq_check_error()
                if not self._acq_worker.is_alive():
                    raise RuntimeError(
                        'Insys ADC processing thread died unexpectedly.')

    def _acq_flush(self, raise_error=True, timeout=None):
        """Wait until the worker has processed every queued buffer."""
        if self._acq_worker is None:
            return
        t0 = time.monotonic()
        while True:
            with self._acq_lock:
                pending = self._acq_pending
            if pending <= 0:
                break
            if not self._acq_worker.is_alive():
                break
            if timeout is not None and time.monotonic() - t0 > timeout:
                break
            time.sleep(_GIM_SWCOMP_POLL_S)
        if raise_error:
            self._acq_check_error()

    def _acq_reset(self, total_points, adc_window, live_mode):
        """Clear the ADC accumulators for a new acquisition or live snapshot."""
        # A previous acquisition (or a mode switch) may still have
        # buffers queued to the background worker: wait for them
        # BEFORE resetting the accumulators the worker writes into.
        if self._acq_worker is not None:
            self._acq_flush(raise_error=False)
            with self._acq_lock:
                self._acq_dirty = None
        # v5 decimate-on-accumulate: with dec_coef > 1 data_raw
        # stores dec-SUMMED samples, dec times fewer of them, in
        # int64 (headroom: values are bounded by
        # scans * gimSum * 2^13 * dec, which can overflow int32).
        # The layout is locked here as _acc_dec: changing the
        # decimation mid-experiment has no effect until the next
        # allocation (live mode re-allocates every snapshot).
        self._acc_dec = int(self.dec_coef)
        if self._acc_dec > 1:
            self.data_raw = np.zeros(
                int(total_points * adc_window * 16
                    // self._acc_dec), dtype=np.int64)
        else:
            self.data_raw = np.zeros(
                int(total_points * adc_window * 16), dtype=np.int32)
        self.count_nip = np.zeros(total_points, dtype=np.int32)
        self.tail_carry = np.empty(0, dtype=np.int32)
        self._last_processed_nid = -1
        # Force re-allocation of self.answer in pulser_acquisition_cycle.
        if hasattr(self, 'answer'):
            del self.answer
        if live_mode == 0:
            self.flag_adc_buffer = 1
        self._live_fresh = int(live_mode == 0)

    def _acq_check_error(self):
        """Re-raise a worker exception in the main thread."""
        exc = self._acq_error
        if exc is not None:
            self._acq_error = None
            raise exc

    def _acq_worker_stop(self, timeout=5.0):
        """Stop the worker (bounded — must never block card release)."""
        w = self._acq_worker
        if w is None:
            return
        try:
            self._acq_queue.put(None)
            w.join(timeout)
        except Exception:
            pass
        self._acq_worker = None
        self._acq_queue = None
        self._acq_pool = None
        self._acq_pool_bufsize = 0

    def digitizer_processing_thread(self, *state):
        """
        Enable (1, default) or disable (0) the background processing
        thread; query with no arguments. Takes effect from the next
        acquisition. With 0 the digitizer runs the synchronous v5 path.
        """
        if self.test_flag != 'test':
            if len(state) == 1:
                self.proc_thread = int(state[0])
            else:
                return self.proc_thread
        elif self.test_flag == 'test':
            if len(state) == 1:
                assert int(state[0]) in (0, 1), \
                    'Incorrect processing thread state; only 0 or 1 is available'
                self.proc_thread = int(state[0])
            else:
                return self.proc_thread

    def digitizer_get_curve(self, p, ph, live_mode=0, integral=False,
                            current_scan=1, total_scan=1,
                            skip_redundant=False, partial=False):
        """
        p - points
        ph - phases

        v6: in experiment mode the ready driver buffers are drained into a
        rotating buffer pool and processed (parse + accumulate + finalize)
        by a single background worker thread, so the processing overlaps
        the acquisition instead of blocking this call; the call returns
        whichever point range the worker finalized since the previous
        call. The drain call of the last scan waits for the worker, so the
        final data is exact. Disable with digitizer_processing_thread(0)
        to get the synchronous v5 path (identical results).

        In live mode (live_mode=1) each returned curve is a snapshot of
        one complete phase cycle: the accumulators are reset when the first
        buffer after the previous snapshot arrives, and buffers are summed
        until every nid has a packet, which may take several buffers when
        the phase cycle is longer than one buffer. Until then the call
        returns (None, None). Live mode always processes synchronously.

        skip_redundant=False (default): every parsed packet is summed into
            the running average — correct on-board-averaging semantics.
        skip_redundant=True: matches the old digitizer_get_curve2
            behaviour — only the first packet of each consecutive
            same-nid run contributes.

        partial=False (default): return the FULL result, exactly as before —
            (di.T, dq.T) of shape (window-samples, points), or the full
            integral pair. (None, None) when no buffer arrived this call.
        partial=True: return only the point range recomputed this call plus
            its bounds — (di[i:j].T, dq[i:j].T, (i, j)) (integral: the
            length-(j-i) sums plus (i, j)); (None, None, None) when no
            buffer arrived. The caller assigns the slice into its own
            full-size array (data[..., i:j] = a) instead of copying the
            whole frame, which keeps the per-readout cost independent of
            the detection-window length and the number of points.
        """
        self.l_mode = live_mode
        self._det_rows_phases = max(1, int(ph))

        if self.test_flag != 'test':

            total_points = int(p * ph)
            adc_window = self.adc_window

            # Lazy allocate on first non-test call; live mode resets when the
            # first buffer of a new snapshot arrives (see the drain loop).
            if self.flag_adc_buffer == 0 and live_mode == 0:
                self._acq_reset(total_points, adc_window, live_mode)

            is_drain = (self.nIP_No_brd == total_points
                        and current_scan == total_scan
                        and live_mode == 0)

            # v6: hand the buffers to the background worker (exp mode only;
            # live mode keeps the synchronous snapshot semantics).
            threaded = (self.proc_thread == 1 and live_mode == 0
                        and self.flag_sum_brd == 1)
            if threaded:
                self._acq_worker_start()

            lo, hi = None, None
            any_processed = False

            # Stall watchdog. The drain below must never block forever: if it
            # did (no trigger, wrong sequence, rep rate too low), the worker
            # could never reach pulser_close(), and the FPGA card can only be
            # released by this process. We bound the *inactivity* time (not the
            # total acquisition time), so a slow-but-progressing acquisition is
            # never aborted -- only a genuinely stalled one is, by raising so the
            # worker's teardown can release the card.
            try:
                _per_point_s = max(1e-3, self.gimSum_brd * self._rep_time_ns() / 1e9)
                # the drain waits for the last stream buffer to fill; allow 2x the estimated fill time
                _fill_s = self.number_adc_window_in_buffer() * _per_point_s
                _stall_timeout_s = max(60.0, 10.0 * _per_point_s, 2.0 * _fill_s + 10.0)
            except Exception:
                _stall_timeout_s = 60.0
            _last_progress_t = time.monotonic()

            while True:
                if threaded:
                    self._acq_check_error()
                BufCnt = self.AdcStreamGetBufState()
                new_bufs = BufCnt - self.nStrmBufTotalCnt_brd
                new_bufs = self.overflow_check(self.strmBufNum_brd, new_bufs,
                                               BufCnt,
                                               self.nStrmBufTotalCnt_brd)

                if new_bufs > 0:
                    _last_progress_t = time.monotonic()
                    if live_mode == 1 and (getattr(self, '_live_fresh', 1)
                                           or self.count_nip.size != total_points):
                        self._acq_reset(total_points, adc_window, live_mode)
                    for _ in range(new_bufs):
                        if threaded:
                            # Rotate pool buffers: the driver copies into a
                            # buffer the worker is NOT reading (the shared
                            # brdDataBuf_brd would be overwritten while the
                            # worker still parses it). pool.get() blocks if
                            # the worker lags — natural backpressure.
                            buf = self._acq_get_pool_buffer()
                            self.AdcStreamGetBuf_buf(buf)
                            with self._acq_lock:
                                self._acq_pending += 1
                            self._acq_queue.put(
                                (buf, p, ph, adc_window, skip_redundant))
                            continue
                        self.AdcStreamGetBuf_buf(self.brdDataBuf_brd)
                        if self.flag_sum_brd == 1:
                            buf_lo, buf_hi = self.gen_2d_array_from_buffer(
                                np.frombuffer(self.brdDataBuf_brd,
                                              dtype=np.int32),
                                adc_window, p, ph, live_mode,
                                skip_redundant=skip_redundant)
                            if buf_lo is not None:
                                lo = (buf_lo if lo is None
                                      else min(lo, buf_lo))
                                hi = (buf_hi if hi is None
                                      else max(hi, buf_hi))
                                any_processed = True
                    self.nStrmBufTotalCnt_brd = BufCnt

                if not is_drain:
                    break
                # Drain exit: any packet of the last nid has been observed.
                # (In threaded mode count_nip / N_IP are worker-updated;
                # FIFO order means the last nid implies all earlier buffers
                # were processed. Plain attribute/element reads are safe
                # under the GIL; the loop just polls until the worker gets
                # there.)
                if (self.count_nip[-1] >= 1
                        and self.N_IP == total_points - 1):
                    break

                # No new buffers this pass: enforce the inactivity watchdog and
                # yield instead of busy-spinning on AdcStreamGetBufState().
                if new_bufs <= 0:
                    if time.monotonic() - _last_progress_t > _stall_timeout_s:
                        raise TimeoutError(
                            'Digitizer acquisition stalled: no new data for '
                            f'{_stall_timeout_s:.0f} s. Aborting so the FPGA card '
                            'can be released (check trigger / rep rate / pulse sequence).'
                        )
                    time.sleep(_GIM_SWCOMP_POLL_S)

            if threaded:
                # The drain call of the last scan must return the EXACT
                # final state: wait for the worker to finish the queue.
                if is_drain:
                    self._acq_flush()
                # Collect the union of point-ranges the worker finalized
                # since the previous call (ranges finalized after this swap
                # stay dirty and are delivered next call).
                with self._acq_lock:
                    rng = self._acq_dirty
                    self._acq_dirty = None
                if rng is None:
                    return (None, None, None) if partial else (None, None)
                i_pt, j_pt = rng
                di = self.answer.real
                dq = self.answer.imag
            else:
                if not any_processed:
                    return (None, None, None) if partial else (None, None)
                if live_mode == 1:
                    # a live snapshot is returned only once every phase has arrived
                    if not self.count_nip.all():
                        return (None, None, None) if partial else (None, None)
                    self._live_fresh = 1
                    lo, hi = 0, total_points - 1

                di, dq = self.pulser_acquisition_cycle(
                    None, None, p, ph, adc_window,
                    acq_cycle=self.detection_phase_list, lo=lo, hi=hi)
                i_pt, j_pt = self._touched_pt_range

            # digitizer_at_exit() and any downstream caller reading the
            # last-computed answer expect these attributes.
            self.data_i_ph = di
            self.data_q_ph = dq

            if integral:
                scale = 0.4 * self._acc_dec
                if partial:
                    res_i, res_q = self._window_sum(di, dq, i_pt, j_pt, scale)
                    return res_i, res_q, (i_pt, j_pt)
                res_i, res_q = self._window_sum(di, dq, 0, di.shape[0], scale)
                return res_i, res_q
            # The returned slices are VIEWS of self.answer (same as the
            # synchronous path). In threaded mode the worker may rewrite a
            # touched column with a fresher running average while the
            # caller reads it — each float32 store is atomic, the affected
            # range is re-marked dirty and redelivered next call, and the
            # drain flush / digitizer_at_exit recompute make the final
            # data exact.
            if partial:
                ai, aq = self._align_det_rows(di[i_pt:j_pt], dq[i_pt:j_pt], lo = i_pt)
                return ai.T, aq.T, (i_pt, j_pt)
            ai, aq = self._align_det_rows(di, dq)
            return ai.T, aq.T

        elif self.test_flag == 'test':

            # Partial mode in test: run the normal test-mode path once and
            # report the full point range as "touched".
            if partial:
                res = self.digitizer_get_curve(
                    p, ph, live_mode=live_mode, integral=integral,
                    current_scan=current_scan, total_scan=total_scan,
                    skip_redundant=skip_redundant)
                a, b = res if res is not None else (None, None)
                if a is None:
                    return None, None, None
                return a, b, (0, int(p))

            # keep _acc_dec (used by the detection-residual shift) consistent
            # with the test-mode integration scale, which uses dec_coef
            self._acc_dec = int(self.dec_coef)
            self.count_nip = np.ones( (int(p * ph)), dtype = np.int32 )
            #####
            rep_rate_pulser = self.rep_rate_pulser[0]
            if rep_rate_pulser[-3:] == ' Hz':
                rep_time = int(1000000000/float(rep_rate_pulser[:-3]))
            elif rep_rate_pulser[-3:] == 'kHz':
                rep_time = int(1000000/float(rep_rate_pulser[:-4]))
            elif rep_rate_pulser[-3:] == 'MHz':
                rep_time = int(1000/float(rep_rate_pulser[:-4]))

            rep_time = self.round_to_closest(rep_time, 3.2)
            min_time = 20
            ###assert( self.gimSum_brd * rep_time/ 1000000 > min_time ), f'Too low number of averages per phase.\nPlease increase number of avegares to { int(1000000 * min_time / rep_time ) + 1 }' 
            #####


            if self.awg_pulses_pulser == 0:
                rect_p_phase = self.phase_array_length_pulser[0]
                if rect_p_phase == 0:
                    rect_p_phase = 1
                    assert( rect_p_phase == ph ), 'Number of phases and number of phases of RECT MW pulses have incompatible size'
                    rect_p_phase = 0
                elif rect_p_phase != 0:
                    assert( rect_p_phase == ph ), 'Number of phases and number of phases of RECT MW pulses have incompatible size'
            elif self.awg_pulses_pulser == 1:
                awg_p_phase = self.phase_array_length_0_awg[0]
                if awg_p_phase == 0:
                    awg_p_phase = 1
                    assert( awg_p_phase == ph ), 'Number of phases and number of phases of AWG MW pulses have incompatible size'
                    awg_p_phase = 0
                elif awg_p_phase != 0:
                    assert( awg_p_phase == ph ), 'Number of phases and number of phases of AWG MW pulses have incompatible size'

            adc_window = self.adc_window
            #self.data_raw = np.zeros( ( int(p * ph) * int( adc_window * 16) ) )
            #self.count_nip = np.ones( (int(p * ph) * 1) )
            #data_i = self.adc_sens * self.data_raw[0::(2*self.dec_coef)]
            #data_q = self.adc_sens * self.data_raw[1::(2*self.dec_coef)]
            
            if self.buffer_ready == 1:
                if integral == False:
                    self.data_i_ph, self.data_q_ph = self.pulser_acquisition_cycle(1, 1, p, ph, adc_window, acq_cycle = self.detection_phase_list)
                    #self.data_i_ph, self.data_q_ph = self.pulser_acquisition_cycle(np.zeros( ( int(p * ph), int( adc_window * 8 / self.dec_coef  ) ) ), np.zeros( ( int(p * ph), int( adc_window * 8 / self.dec_coef  ) ) ), p, ph, adc_window, acq_cycle = self.detection_phase_list)

                    self.buffer_ready = 0
                    ai, aq = self._align_det_rows(self.data_i_ph, self.data_q_ph)
                    return ai.T, aq.T #, None#, self.buffer_ready + 1
                elif integral == True:
                    #self.data_i_ph, self.data_q_ph = self.pulser_acquisition_cycle(np.zeros( ( int(p * ph), int( adc_window * 8 / self.dec_coef  ) ) ), np.zeros( ( int(p * ph), int( adc_window * 8 / self.dec_coef ) ) ), p, ph, adc_window, acq_cycle = self.detection_phase_list)
                    #general.message( len(np.sum( ((self.data_i_ph))[:, self.win_left:self.win_right], axis = 1 )) )
                    self.data_i_ph, self.data_q_ph = self.pulser_acquisition_cycle(1, 1, p, ph, adc_window, acq_cycle = self.detection_phase_list)
                    self.buffer_ready = 0

                    scale = 0.4 * self.dec_coef
                    res_i, res_q = self._window_sum(self.data_i_ph, self.data_q_ph,
                                                    0, self.data_i_ph.shape[0], scale)

                    return  res_i, res_q#, self.buffer_ready + 1

            elif self.buffer_ready == 0:
                if integral == False:
                    self.buffer_ready = 0
                    #return self.data_i_ph_T, self.data_q_ph_T#, self.buffer_ready
                    return None, None #, None#, 0
                elif integral == True:
                    self.buffer_ready = 0
                    #return np.sum( (self.data_i_ph).T[:, self.win_left:self.win_right], axis = 1 ), np.sum( (self.data_q_ph).T[:, self.win_left:self.win_right], axis = 1 ), self.buffer_ready
                    return None, None#, 0

    def digitizer_number_of_averages(self, *averages):
        """
        Set or query number of averages;
        Input: digitizer_number_of_averages(10); Number of averages from 1 to 10000; 0 is infinite averages
        Default: 2;
        Output: '100'
        """
        if self.test_flag != 'test':
            #self.setting_change_count = 1

            if len(averages) == 1:
                ave = int(averages[0])
                self.gimSum_brd = ave
            elif len(averages) == 0:
                return self.gimSum_brd

            # to update on-the-fly
            #if self.state == 0:
            #    pass
            #elif self.state == 1:

            #    # change card mode and memory
            #    if self.card_mode == 2:
            #        spcm_dwSetParam_i32(self.hCard, SPC_MEMSIZE, int( self.points * self.aver ) )
            #        #spcm_dwSetParam_i32(self.hCard, SPC_SEGMENTSIZE, self.points )

            #    # correct buffer size
            #    if self.channel == 1 or self.channel == 2:
                
            #        if self.card_mode == 2:
            #            self.qwBufferSize = uint64 (int( self.points * self.aver ) * 1 * 1)

            #    elif self.channel == 3:

            #        if self.card_mode == 2:
            #            self.qwBufferSize = uint64 (int( self.points * self.aver ) * 1 * 2)

            #    spcm_dwSetParam_i32 (self.hCard, SPC_M2CMD, M2CMD_CARD_WRITESETUP)

        elif self.test_flag == 'test':
            #self.setting_change_count = 1

            if len(averages) == 1:
                ave = int(averages[0])
                assert( ave >= 1 and ave <= 10000 ), "Incorrect number of averages; Should be 1 <= Averages <= 10000"
                self.gimSum_brd = ave

            elif len(aver) == 0:
                return self.gimSum_brd     
            else:
                assert( 1 == 2 ), 'Incorrect argument'

    def digitizer_window(self):
        """
        Special function for reading integration window
        """
        return ( self.win_right - self.win_left ) * 1000 / self.sample_rate

    def digitizer_decimation(self, *dec):
        """
        Special function for decimation

        Since v5 the decimation is applied while the data is accumulated
        (decimate-on-accumulate), so the coefficient is locked when the
        first acquisition call allocates the accumulator: set it BEFORE
        starting the experiment. Changing it mid-experiment takes effect
        from the next allocation (next experiment; in live mode from the
        next call, since live mode re-allocates every call).
        """
        if self.test_flag != 'test':
            if  len(dec) == 1:
                self.dec_coef = int(dec[0])
            elif len(dec) == 0:
                return self.dec_coef

        elif self.test_flag == 'test':
            if  len(dec) == 1:
                assert ( (int(dec[0]) == 1) or (int(dec[0]) == 2) or (int(dec[0]) == 4) ), "Incorrect decimation coefficient. The available coefficients are [1, 2, 4]"
                self.dec_coef = int(dec[0])
            elif len(dec) == 0:
                return self.dec_coef

    def digitizer_iq_correction(self, *state):
        """
        Enable, disable or query the receive I/Q correction;
        Removes the mirror term b*conj(s) of the receiver from the I/Q data inside
        digitizer_demodulate, with b taken from the per-IF rx_cal_* table of
        PB_Insys_DAC_config.ini at the AWG IF = -demodulation frequency;
        b is scaled by the mean square of the detection phase factors (+-x: 1, +-y: -1),
        since a cycle with as many +-y as +-x receiver steps already cancels the mirror.
        Input: digitizer_iq_correction('On'); digitizer_iq_correction('Off')
        Default: rx_cal_enable from the config file;
        Output: 'On'
        """
        if self.test_flag != 'test':
            if len(state) == 1:
                self.rx_cal_on_adc = ( str(state[0]) == 'On' )
            elif len(state) == 0:
                return 'On' if self.rx_cal_on_adc else 'Off'

        elif self.test_flag == 'test':
            if len(state) == 1:
                assert( str(state[0]) == 'On' or str(state[0]) == 'Off' ), "Incorrect state; Should be 'On' or 'Off'"
                self.rx_cal_on_adc = ( str(state[0]) == 'On' )
            elif len(state) == 0:
                return 'On' if self.rx_cal_on_adc else 'Off'
            else:
                assert( 1 == 2 ), 'Incorrect arguments'

    def _rx_cal_b(self, iq_freq_mhz):
        """Return the complex receive mirror coefficient b at demodulation frequency iq_freq_mhz (scalar or array); 0 when off or at 0 MHz."""
        f = -np.asarray(iq_freq_mhz, dtype = float)
        if not self.rx_cal_on_adc or len(self.rx_cal_freq_adc) == 0:
            return np.zeros_like(f, dtype = complex)
        b = np.interp(f, self.rx_cal_freq_adc, self.rx_cal_b_re_adc) + 1j * np.interp(f, self.rx_cal_freq_adc, self.rx_cal_b_im_adc)
        # 0 MHz means no demodulation (RECT, raw preview); the table has no data there
        return np.where(f == 0, 0j, b)

    def digitizer_read_settings(self):
        """
        Special function for reading settings of the digitizer from the special file
        """
        if self.test_flag != 'test':

            path_to_main = os.path.abspath( os.getcwd() )
            path_file = os.path.join(path_to_main, '..', 'atomize/control_center/digitizer_insys.param')
            #path_file = os.path.join(path_to_main, 'digitizer_insys.param')
            file_to_read = open(path_file, 'r', encoding='utf-8')

            text_from_file = file_to_read.read().split('\n')
            # ['Points: 224', 'Sample Rate: 250', 'Posstriger: 16', 'Range: 500', 'CH0 Offset: 0', 'CH1 Offset: 0',
            # 'Window Left: 0', 'Window Right: 0', '']

            points = str( text_from_file[0].split(': ')[1] )
            self.points =round( float(points.split(' ')[0]), 1)
            #self.digitizer_number_of_points( points )

            #self.sample_rate = int( text_from_file[1].split(' ')[2] )
            #self.digitizer_sample_rate( sample_rate )

            #self.posttrig_points = int( text_from_file[2].split(' ')[1] )
            #self.digitizer_posttrigger( posttrigger )

            #self.amplitude_0 = int( text_from_file[3].split(' ')[1] )
            #self.amplitude_1 = int( text_from_file[3].split(' ')[1] )
            #self.digitizer_amplitude( amplitude )

            #self.offset_0 = int( text_from_file[4].split(' ')[2] )
            #self.offset_1 = int( text_from_file[5].split(' ')[2] )
            #self.digitizer_offset('CH0', ch0_offset, 'CH1', ch1_offset)

            self.win_left = int( text_from_file[6].split(' ')[2] )
            self.win_right = 1 + int( text_from_file[7].split(' ')[2] )

            self.dec_coef = int( text_from_file[8].split(' ')[1] )

            # phase corrections (worker units: rad, rad/s, rad/s^2). Guard for old
            # param files written before these lines existed -> default to 0.0
            self.zero_order, self.first_order, self.second_order = 0.0, 0.0, 0.0
            if len( text_from_file ) > 9 and text_from_file[9].startswith('Zero order:'):
                self.zero_order = float( text_from_file[9].split(' ')[2] )
                self.first_order = float( text_from_file[10].split(' ')[2] )
                self.second_order = float( text_from_file[11].split(' ')[2] )
            #self.digitizer_setup()
            return self.points

        elif self.test_flag == 'test':
            
            #self.digitizer_card_mode('Average')
            #self.digitizer_clock_mode('External')
            #self.digitizer_reference_clock(100)
            
            path_to_main = os.path.abspath( os.getcwd() )
            path_file = os.path.join(path_to_main, '..', 'atomize/control_center/digitizer_insys.param')
            #path_file = os.path.join(path_to_main, 'digitizer_insys.param')
            file_to_read = open(path_file, 'r', encoding='utf-8')

            text_from_file = file_to_read.read().split('\n')
            # ['Points: 224', 'Sample Rate: 250', 'Posstriger: 16', 'Range: 500', 'CH0 Offset: 0', 'CH1 Offset: 0',
            # 'Window Left: 0', 'Window Right: 0', '']
            points = str( text_from_file[0].split(': ')[1] )

            self.points = round( float(points.split(' ')[0]), 1)
            #self.digitizer_number_of_points( points )

            #sample_rate = int( text_from_file[1].split(' ')[2] )
            #self.digitizer_sample_rate( sample_rate )

            #posttrigger = int( text_from_file[2].split(' ')[1] )
            #self.digitizer_posttrigger( posttrigger )

            #amplitude = int( text_from_file[3].split(' ')[1] )
            #self.digitizer_amplitude( amplitude )

            #ch0_offset = int( text_from_file[4].split(' ')[2] )
            #ch1_offset = int( text_from_file[5].split(' ')[2] )
            #self.digitizer_offset('CH0', ch0_offset, 'CH1', ch1_offset)

            self.win_left = int( text_from_file[6].split(' ')[2] )
            self.win_right = 1 + int( text_from_file[7].split(' ')[2] )

            self.dec_coef = int( text_from_file[8].split(' ')[1] )

            # phase corrections (worker units: rad, rad/s, rad/s^2). Guard for old
            # param files written before these lines existed -> default to 0.0
            self.zero_order, self.first_order, self.second_order = 0.0, 0.0, 0.0
            if len( text_from_file ) > 9 and text_from_file[9].startswith('Zero order:'):
                self.zero_order = float( text_from_file[9].split(' ')[2] )
                self.first_order = float( text_from_file[10].split(' ')[2] )
                self.second_order = float( text_from_file[11].split(' ')[2] )
            return self.points

    def digitizer_sample_rate(self):
        """
        Set or query sample rate;
        Input: digitizer_sample_rate('500'); Sample rate is in MHz
        Default: '2500';
        Output: '2500 MHz'
        """
        if self.test_flag != 'test':
            return f'{int( self.sample_rate_adc / self.dec_coef )} MHz'

        elif self.test_flag == 'test':
            return self.test_sample_rate

    def digitizer_window_points(self):
        # self.adc_window is in pulser counts => 3.2 ns to 0.4 ns (x8)
        return int( self.adc_window * 8 / self.dec_coef )

    def digitizer_at_exit(self, integral = False):
        if self.test_flag != 'test':
            # v6: make the final data exact regardless of how the
            # experiment ended (normal drain or Stop mid-scan): wait for
            # the background worker to finish any queued buffers, then
            # recompute the full answer from the accumulators. Best-effort
            # (never raises) — this runs on script teardown paths.
            try:
                if (getattr(self, '_acq_worker', None) is not None
                        and self.flag_adc_buffer == 1
                        and hasattr(self, 'answer')):
                    self._acq_flush(raise_error=False)
                    phases = len(self.detection_phase_list)
                    total = int(self.count_nip.size)
                    self.pulser_acquisition_cycle(
                        None, None, total // phases, phases,
                        self.adc_window,
                        acq_cycle=self.detection_phase_list,
                        lo=0, hi=total - 1)
                    self.data_i_ph = self.answer.real
                    self.data_q_ph = self.answer.imag
                    self._det_rows_phases = max(1, int(phases))
            except Exception:
                pass
            if integral == False:
                #self.data_i_ph, self.data_q_ph = self.pulser_acquisition_cycle(1, 1, p, ph, adc_window, acq_cycle = self.detection_phase_list)
                ai, aq = self._align_det_rows(self.data_i_ph, self.data_q_ph)
                return ai.T, aq.T
            elif integral == True:
                #self.data_i_ph, self.data_q_ph = self.pulser_acquisition_cycle(1, 1, p, ph, adc_window, acq_cycle = self.detection_phase_list)
                res_i, res_q = self._window_sum(self.data_i_ph, self.data_q_ph,
                                                0, self.data_i_ph.shape[0], 1 * 0.4 * self._acc_dec)
                return res_i, res_q

        elif self.test_flag == 'test':
            if integral == False:
                #self.data_i_ph, self.data_q_ph = self.pulser_acquisition_cycle(1, 1, p, ph, adc_window, acq_cycle = self.detection_phase_list)
                ai, aq = self._align_det_rows(self.data_i_ph, self.data_q_ph)
                return ai.T, aq.T
            elif integral == True:
                #self.data_i_ph, self.data_q_ph = self.pulser_acquisition_cycle(1, 1, p, ph, adc_window, acq_cycle = self.detection_phase_list)
                res_i, res_q = self._window_sum(self.data_i_ph, self.data_q_ph,
                                                0, self.data_i_ph.shape[0], 1 * 0.4 * self.dec_coef)
                return res_i, res_q

    ####################DAC#######################
    def awg_name(self):
        answer = 'Insys 1.25 GHz 16 bit DAC'
        return answer

    def awg_update(self):
        """
        Start AWG card. No argument; No output
        Default settings:
        Sample clock is 1250 MHz; Clock mode is 'Internal'; Reference clock is 100 MHz; Card mode is 'Single';
        Trigger channel is 'External'; Trigger mode is 'Positive'; Loop is infinity; Trigger delay is 0;
        Enabled channels is CH0 and CH1; Amplitude of CH0 is '260 mV'; Amplitude of CH1 is '260 mV';
        Number of segments is 1; Card memory size is 64 samples;
        """
        if self.test_flag != 'test':

            if self.reset_count_awg == 0 or self.shift_count_awg == 1 or self.increment_count_awg == 1 or self.setting_change_count_awg == 1:

                self.update_counter_awg += 1
                self.channel_1 , self.channel_2 = self.define_buffer_single_joined_awg()

                self.shift_count_pulser = 1
                

                self.reset_count_awg = 1
                self.shift_count_awg = 0
                self.increment_count_awg = 0
                self.setting_change_count_awg = 0

            else:
                pass

        elif self.test_flag == 'test':
            # to run several important checks
            if self.reset_count_awg == 0 or self.shift_count_awg == 1 or self.increment_count_awg == 1 or self.setting_change_count_awg == 1:

                self.update_counter_awg += 1
                self.channel_1 , self.channel_2 = self.define_buffer_single_joined_awg()

                self.shift_count_pulser = 1


                self.reset_count_awg = 1
                self.shift_count_awg = 0
                self.increment_count_awg = 0
                self.setting_change_count_awg = 0

            else:
                pass
    
    def awg_pulse(self, name = 'P0', channel = 'CH0', func = 'SINE', frequency = '200 MHz', phase = 0, delta_phase = 0, phase_list = [], length = '16 ns', sigma = '0 ns', length_increment = '0 ns', start = '0 ns', delta_start = '0 ns', amplitude = 100, n = 1, b = 0.02):
        """
        A function for awg pulse creation;
        The possible arguments:
        NAME,
        CHANNEL (CHO, CH1), FUNC (SINE, GAUSS, SINC, BLANK, WURST, SECH/TANH), 
        FREQUENCY (1 - 280 MHz), for WURST frequency is a tuple: (center_freq, sweep_freq)
        PHASE (in rad),
        DELTA_PHASE (in rad), phase 1000 means random phase
        PHASE_LIST in ['+x', '-x', '+y', '-y'] 
        LENGTH (in ns, us; should be longer than sigma; minimun is 10 ns; maximum is 1900 ns), 
        SIGMA (sigma for gauss; sinc (length = 32 ns, sigma = 16 ns means +-2pi); sine for uniformity )
        INCREMENT (in ns, us, ms; for incrementing both sigma and length)
        START (in ns, us, ms; for joined pulses in 'Single mode')
        DELTA_START (in ns, us, ms; for joined pulses in 'Single mode')
        AMPLITUDE (in %; additional coefficient to adjust pulse amplitudes)
        N (in arb u); special coefficient for WURST and SECH/TANH pulse determining the steepness of the amplitude function
        b (in ns^-1); special coefficient for SECH/TANH pulse determining the truncation parameter

        Buffer according to arguments will be filled after
        """
        if self.test_flag != 'test':
            d_coef = 100 / amplitude

            pulse = {'name': name, 'channel': channel, 'function': func, 'frequency': frequency, 'phase' : phase, 'delta_phase': delta_phase, 'length': length, 'sigma': sigma, 'length_increment': length_increment, 'start': start, 'delta_start': delta_start, 'amp': d_coef, 'phase_list': phase_list, 'n': n, 'b': b }

            # length
            temp_length = length.split(" ")
            if temp_length[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_length[1]]
                p_length_raw = coef*float(temp_length[0])

                p_length = self.round_to_closest(p_length_raw, self.awg_grid_ns)
                if p_length != p_length_raw:
                    general.message(f"Pulse length is not divisible by 3.2. The closest available Pulse length of {p_length} is used")

                pulse['length'] = str(p_length) + ' ns'

            # sigma
            temp_sigma = sigma.split(" ")
            if temp_sigma[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_sigma[1]]
                p_sigma_raw = coef*float(temp_sigma[0])

                p_sigma = self.round_to_closest(p_sigma_raw, self.awg_grid_ns)
                if p_sigma != p_sigma_raw:
                    general.message(f"Pulse sigma is not divisible by 3.2. The closest available Pulse sigma of {p_sigma} is used")

                if (p_sigma == 0) and (func == 'GAUSS'):
                    general.message(f"GAUSS pulse {temp_name} with sigma = 0.0 ns is used")

                pulse['sigma'] = str(p_sigma) + ' ns'

            # increment
            temp_increment = length_increment.split(" ")
            if temp_increment[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_increment[1]]
                p_increment_raw = coef*float(temp_increment[0])
                p_increment = self.round_to_closest(p_increment_raw, self.awg_grid_ns)
                if p_increment != p_increment_raw:
                    general.message(f"Pulse increment is not divisible by 3.2. The closest available Pulse increment of {p_increment} ns is used")

                pulse['length_increment'] = str(p_increment) + ' ns'

            # start
            temp_start = start.split(" ")
            if temp_start[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_start[1]]
                p_start_raw = coef*float(temp_start[0])
                p_start = self.round_to_closest(p_start_raw, self.awg_grid_ns)
                if p_start != p_start_raw:
                    general.message(f"Pulse start is not divisible by 3.2. The closest available Pulse start of {p_start} ns is used")

                pulse['start'] = str(p_start) + ' ns'

            # delta_start
            temp_delta_start = delta_start.split(" ")
            if temp_delta_start[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_delta_start[1]]
                p_delta_start_raw = coef*float(temp_delta_start[0])
                p_delta_start = self.round_to_closest(p_delta_start_raw, self.awg_grid_ns)
                if p_delta_start != p_delta_start_raw:
                    general.message(f"Pulse delta start is not divisible by 3.2. The closest available Pulse delta start of {p_delta_start} ns is used")

                pulse['delta_start'] = str(p_delta_start) + ' ns'

            self.pulse_array_awg.append( pulse )
            # for saving the initial pulse_array without increments
            # deepcopy helps to create a TRULY NEW array and not a link to the object
            self.pulse_array_init_awg = deepcopy( self.pulse_array_awg )
            # pulse_name array
            self.pulse_name_array_awg.append( pulse['name'] )

            # For Single/Multi mode checking
            # Only one pulse per channel for Single
            # Number of segments equals to number of pulses for each channel
            if channel == 'CH0':
                self.pulse_ch0_array_awg.append( pulse['name'] )
                # phase_list's length
                self.phase_array_length_0_awg.append(len(list(phase_list)))
            
        elif self.test_flag == 'test':
            assert( amplitude > 0 ), 'Amplitude should be higher than 0%'

            d_coef = 100 / amplitude

            pulse = {'name': name, 'channel': channel, 'function': func, 'frequency': frequency, 'phase' : phase, 'delta_phase' : delta_phase, 'length': length, 'sigma': sigma, 'length_increment': length_increment, 'start': start, 'delta_start': delta_start, 'amp': d_coef, 'phase_list': phase_list, 'n': n, 'b': b }

            if channel == 'CH0':
                # phase_list's length
                self.phase_array_length_0_awg.append(len(list(phase_list)))
            else:
                assert (1 == 2), 'Incorrect channel is given. Only CH0 is available'

            # Checks
            # two equal names
            temp_name = str(name)
            set_from_list = set(self.pulse_name_array_awg)
            if temp_name in set_from_list:
                assert (1 == 2), 'Two pulses have the same name. Please, rename'

            self.pulse_name_array_awg.append( pulse['name'] )

            # channels
            temp_ch = str(channel)
            assert (temp_ch in self.channel_dict_awg), 'Incorrect channel. Only CH0 or CH1 are available'

            # for Single/Multi mode checking
            if channel == 'CH0':
                self.pulse_ch0_array_awg.append( pulse['name'] )
            elif channel == 'CH1':
                self.pulse_ch1_array_awg.append( pulse['name'] )

            # Function type
            temp_func = str(func)
            assert (temp_func in self.function_dict_awg), 'Incorrect pulse type. Only SINE, GAUSS, SINC, BLANK, WURST, and SECH/TANH pulses are available'
            if temp_func == 'WURST' or temp_func == 'TEST2' or temp_func == 'SECH/TANH':
                assert ( len(frequency) == 2 ), 'For WURST and SECH/TANH pulses frequency should be a tuple: frequency = ("Center MHz", "Sweep MHz")'

            # Frequency
            if temp_func != 'WURST' and temp_func != 'TEST2' and temp_func != 'SECH/TANH':
                temp_freq = frequency.split(" ")
                coef = temp_freq[1]
                p_freq = float(temp_freq[0])
                assert (coef == 'MHz'), 'Incorrect frequency dimension. Only MHz is possible'
                assert(p_freq >= self.min_freq_awg), 'Frequency is lower than minimum available (' + str(self.min_freq_awg) +' MHz)'
                assert(p_freq < self.max_freq_awg), 'Frequency is longer than minimum available (' + str(self.max_freq_awg) +' MHz)'
            else:
                temp_freq_st = frequency[0].split(" ")
                temp_freq_end = frequency[1].split(" ")
                coef_st = temp_freq_st[1]
                coef_end = temp_freq_end[1]
                p_freq_st = float(temp_freq_st[0])
                p_freq_end = float(temp_freq_end[0])
                assert (coef_st == 'MHz' and coef_end == 'MHz'), 'Incorrect frequency dimension. Only MHz is possible'
                assert(p_freq_st >= self.min_freq_awg and p_freq_end >= self.min_freq_awg), 'Frequency is lower than minimum available (' + str(self.min_freq_awg) +' MHz)'
                assert(p_freq_st < self.max_freq_awg and p_freq_end < self.max_freq_awg), 'Frequency is longer than minimum available (' + str(self.max_freq_awg) +' MHz)'
                #assert(p_freq_end > p_freq_st), 'End frequency in WURST pulse should be higher than start frequency)'

            # length
            temp_length = length.split(" ")
            if temp_length[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_length[1]]
                p_length_raw = coef*float(temp_length[0])

                p_length = self.round_to_closest(p_length_raw, self.awg_grid_ns)
                if p_length != p_length_raw:
                    general.message(f"Pulse length is not divisible by 3.2. The closest available Pulse length of {p_length} is used")

                pulse['length'] = str(p_length) + ' ns'
                assert( round(remainder(p_length, self.awg_grid_ns), 2) == 0), f'Pulse length should be divisible by {self.awg_grid_ns}'

                assert(p_length >= self.min_pulse_length_awg), 'Pulse is shorter than minimum available length (' + str(self.min_pulse_length_awg) +' ns)'
                assert(p_length < self.max_pulse_length_awg), 'Pulse is longer than maximum available length (' + str(self.max_pulse_length_awg) +' ns)'
            else:
                assert( 1 == 2 ), 'Incorrect time dimension (ms, us, ns)'

            # sigma
            temp_sigma = sigma.split(" ")
            if temp_sigma[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_sigma[1]]
                p_sigma_raw = coef*float(temp_sigma[0])

                p_sigma = self.round_to_closest(p_sigma_raw, self.awg_grid_ns)
                if p_sigma != p_sigma_raw:
                    general.message(f"Pulse sigma is not divisible by 3.2. The closest available Pulse sigma of {p_sigma} is used")

                if (p_sigma == 0) and (temp_func == 'GAUSS'):
                    general.message_test(f"GAUSS pulse {temp_name} with sigma = 0.0 ns is used")

                pulse['sigma'] = str(p_sigma) + ' ns'

                assert( round(remainder(p_sigma, self.awg_grid_ns), 2) == 0), f'Pulse sigma should be divisible by {self.awg_grid_ns}'

                assert(p_sigma >= self.min_pulse_length_awg), 'Sigma is shorter than minimum available length (' + str(self.min_pulse_length_awg) +' ns)'
                assert(p_sigma < self.max_pulse_length_awg), 'Sigma is longer than maximum available length (' + str(self.max_pulse_length_awg) +' ns)'
            else:
                assert( 1 == 2 ), 'Incorrect time dimension (ms, us, ns)'

            # length should be longer than sigma
            assert( p_length >= p_sigma ), 'Pulse length should be longer or equal to sigma'

            # increment
            temp_increment = length_increment.split(" ")
            if temp_increment[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_increment[1]]
                p_increment_raw = coef*float(temp_increment[0])
                p_increment = self.round_to_closest(p_increment_raw, self.awg_grid_ns)
                if p_increment != p_increment_raw:
                    general.message(f"Pulse increment is not divisible by 3.2. The closest available Pulse increment of {p_increment} ns is used")

                pulse['length_increment'] = str(p_increment) + ' ns'
                assert( round(remainder(p_increment, self.awg_grid_ns), 2) == 0), f'Pulse increment should be divisible by {self.awg_grid_ns}'

                assert (p_increment >= 0 and p_increment < self.max_pulse_length_awg), \
                'Length and sigma increment is longer than maximum available length or negative'
            else:
                assert( 1 == 2 ), 'Incorrect time dimension (ms, us, ns)'

            # start
            temp_start = start.split(" ")
            if temp_start[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_start[1]]
                p_start_raw = coef*float(temp_start[0])
                p_start = self.round_to_closest(p_start_raw, self.awg_grid_ns)
                if p_start != p_start_raw:
                    general.message(f"Pulse start is not divisible by 3.2. The closest available Pulse start of {p_start} ns is used")

                pulse['start'] = str(p_start) + ' ns'

                assert(p_start >= 0), 'Pulse start should be a positive number'
                assert( round(remainder(p_start, self.awg_grid_ns), 2) == 0), f'Pulse start should be divisible by {self.awg_grid_ns}'
            else:
                assert( 1 == 2 ), 'Incorrect time dimension (ms, us, ns)'

            # delta_start
            temp_delta_start = delta_start.split(" ")
            if temp_delta_start[1] in self.timebase_dict:
                coef = self.timebase_dict[temp_delta_start[1]]
                p_delta_start_raw = coef*float(temp_delta_start[0])
                p_delta_start = self.round_to_closest(p_delta_start_raw, self.awg_grid_ns)
                if p_delta_start != p_delta_start_raw:
                    general.message(f"Pulse delta start is not divisible by 3.2. The closest available Pulse delta start of {p_delta_start} ns is used")

                pulse['delta_start'] = str(p_delta_start) + ' ns'

                assert(p_delta_start >= 0), 'Pulse delta start should be a positive number'
                assert( round(remainder(p_delta_start, self.awg_grid_ns), 2) == 0), f'Pulse delta start should be divisible by {self.awg_grid_ns}'
            else:
                assert( 1 == 2 ), 'Incorrect time dimension (ms, us, ns)'

            # d_coef
            temp_amp = float( d_coef )
            #assert(temp_amp != 0), 'Amplification coefficient should not be zero'
            assert(temp_amp >= 1), 'Amplitude should be less or equal to 100%'

            # b
            temp_b = float( b )
            assert(temp_b > 0), 'Parameter b should be more than 0'

            self.pulse_array_awg.append( pulse )
            self.pulse_array_init_awg = deepcopy(self.pulse_array_awg)

    def awg_next_phase(self):
        """
        A function for phase cycling. It works using phase_list decleared in awg_pulse():
        phase_list = ['-y', '+x', '-x', '+x']
        self.current_phase_index_awg is an iterator of the current phase
        functions awg_shift() and awg_increment() reset the iterator

        after calling awg_next_phase() the next phase is taken from phase_list

        the length of all phase lists specified for different pulses has to be the same
        
        the function also immediately sends a new buffer to awg card as
        a function awg_update() does.
        """
        # Defend against pulse sequences without any AWG MW pulses: phase
        # cycling needs at least one such pulse, otherwise phase_array_length_0_awg
        # is empty and every self.phase_array_length_0_awg[0] look-up below
        # (and the later one in digitizer_get_curve) would raise
        # "list index out of range". We test the AWG pulse array itself rather
        # than phase_array_length_0_awg, because in test mode the DETECTION pulse
        # also appends to that list (so it is not a reliable "has AWG pulses"
        # flag) -- this is the no-AWG-pulse case seen in the awg-phasing tune.
        if len(self.pulse_array_awg) == 0:
            raise ValueError('No AWG MW pulses are defined; nothing to phase cycle. '
                'Please add at least one AWG MW pulse with a non-zero length.')

        if self.test_flag != 'test':
            for index, element in enumerate(self.pulse_array_awg):
                if len(list(element['phase_list'])) != 0:
                    if element['phase_list'][self.current_phase_index_awg] == '+x':
                        element['phase'] = self.pulse_array_init_awg[index]['phase']

                        if self.phase_array_length_0_awg[0] == 1:
                            pass
                        else:
                            self.reset_count_awg = 0

                    elif element['phase_list'][self.current_phase_index_awg] == '-x':
                        element['phase'] = self.pulse_array_init_awg[index]['phase'] + np.pi #+ self.phase_x
                        
                        if self.phase_array_length_0_awg[0] == 1:
                            pass
                        else:
                            self.reset_count_awg = 0

                    elif element['phase_list'][self.current_phase_index_awg] == '+y':
                        element['phase'] = self.pulse_array_init_awg[index]['phase'] + np.pi / 2

                        if self.phase_array_length_0_awg[0] == 1:
                            pass
                        else:
                            self.reset_count_awg = 0

                    elif element['phase_list'][self.current_phase_index_awg] == '-y':
                        element['phase'] = self.pulse_array_init_awg[index]['phase'] + 3 * np.pi / 2

                        if self.phase_array_length_0_awg[0] == 1:
                            pass
                        else:
                            self.reset_count_awg = 0

            if self.phase_array_length_0_awg[0] == 1:
                pass
            else:
                self.current_phase_index_awg += 1

            self.awg_update()

        elif self.test_flag == 'test':
            # check that the length is equal (compare all elements in self.phase_array_length)
            gr = groupby(self.phase_array_length_0_awg)

            if (next(gr, True) and not next(gr, False)) == False:
                assert(1 == 2), 'Phase sequence for CH0 does not have equal length'

            gr = groupby(self.phase_array_length_1_awg)
            if (next(gr, True) and not next(gr, False)) == False:
                assert(1 == 2), 'Phase sequence for CH1 does not have equal length'

            for index, element in enumerate(self.pulse_array_awg):
                if len(list(element['phase_list'])) != 0:
                    if element['phase_list'][self.current_phase_index_awg] == '+x':
                        element['phase'] = self.pulse_array_init_awg[index]['phase']

                        if self.phase_array_length_0_awg[0] == 1:
                            pass
                        else:
                            self.reset_count_awg = 0

                    elif element['phase_list'][self.current_phase_index_awg] == '-x':
                        element['phase'] = self.pulse_array_init_awg[index]['phase'] + np.pi

                        if self.phase_array_length_0_awg[0] == 1:
                            pass
                        else:
                            self.reset_count_awg = 0

                    elif element['phase_list'][self.current_phase_index_awg] == '+y':
                        element['phase'] = self.pulse_array_init_awg[index]['phase'] + np.pi / 2

                        if self.phase_array_length_0_awg[0] == 1:
                            pass
                        else:
                            self.reset_count_awg = 0

                    elif element['phase_list'][self.current_phase_index_awg] == '-y':
                        element['phase'] = self.pulse_array_init_awg[index]['phase'] + 3 * np.pi / 2

                        if self.phase_array_length_0_awg[0] == 1:
                            pass
                        else:
                            self.reset_count_awg = 0

                    else:
                        assert( 1 == 2 ), 'Incorrect phase name (+x, -x, +y, -y)'

            if self.phase_array_length_0_awg[0] == 1:
                pass
            else:
                self.current_phase_index_awg += 1
            self.awg_update()

    def awg_redefine_delta_start(self, *, name, delta_start):
        """
        A function for redefining delta_start of the specified pulse for Single Joined mode.
        awg_redefine_delta_start(name = 'P0', delta_start = '10 ns') changes delta_start of the 'P0' pulse to 10 ns.
        The main purpose of the function is non-uniform sampling.

        def func(*, name1, name2): defines a function without default values of key arguments
        """

        if self.test_flag != 'test':
            names_list = [name] if isinstance(name, str) else name
            delta_starts_list = [delta_start] if isinstance(delta_start, str) else delta_start

            for name, d_start in zip(names_list, delta_starts_list):

                temp_delta_start = d_start.split(" ")
                if len(temp_delta_start) < 2 or temp_delta_start[1] not in self.timebase_dict:
                    continue
                
                coef = self.timebase_dict[temp_delta_start[1]]
                p_delta_start_raw = coef * float(temp_delta_start[0])
                p_delta_start = self.round_to_closest(p_delta_start_raw, self.awg_grid_ns)
                
                if p_delta_start != p_delta_start_raw:
                    general.message(f"Pulse Delta Start of {p_delta_start_raw} is not divisible by 3.2. The closest available Pulse Delta Start {p_delta_start} ns is used")
                

                for i, pulse in enumerate(self.pulse_array_awg):
                    if pulse['name'] == name:
                        new_val = f"{p_delta_start} ns"
                        pulse['delta_start'] = new_val
                        self.shift_count_awg = 1

        elif self.test_flag == 'test':
            
            names_list = [name] if isinstance(name, str) else name
            delta_starts_list = [delta_start] if isinstance(delta_start, str) else delta_start

            for name, d_start in zip(names_list, delta_starts_list):
                assert( name in self.pulse_name_array_awg ), 'Pulse with the specified name is not defined'

                temp_delta_start = d_start.split(" ")
                if len(temp_delta_start) < 2 or temp_delta_start[1] not in self.timebase_dict:
                    assert( 1 == 2 ), 'Incorrect time dimension (s, ms, us, ns)'
                
                coef = self.timebase_dict[temp_delta_start[1]]
                p_delta_start_raw = coef * float(temp_delta_start[0])
                p_delta_start = self.round_to_closest(p_delta_start_raw, self.awg_grid_ns)
                
                if p_delta_start != p_delta_start_raw:
                    general.message(f"Pulse Delta Start of {p_delta_start_raw} is not divisible by 3.2. The closest available Pulse Delta Start {p_delta_start} ns is used")
                
                assert(round(remainder(p_delta_start, self.awg_grid_ns), 2) == 0), f'Pulse Delta Start should be divisible by {self.awg_grid_ns}'
                assert(p_delta_start >= 0), 'Pulse Delta Start is a negative number'

                for i, pulse in enumerate(self.pulse_array_awg):
                    if pulse['name'] == name:
                        new_val = f"{p_delta_start} ns"
                        pulse['delta_start'] = new_val
                        self.shift_count_awg = 1

    def awg_redefine_frequency(self, *, name, freq):
        """
        A function for redefining frequency of the specified pulse.
        awg_redefine_frequency(name = 'P0', freq = '100 MHz') changes frequency of the 'P0' pulse to 100 MHz.

        def func(*, name1, name2): defines a function without default values of key arguments
        """

        # Normalize the batch shape from ``name`` (not ``freq``): a WURST / SECH-TANH
        # pulse carries its frequency as a two-element [f_start, f_end] sweep pair,
        # which is itself a list. Deciding single-vs-batch from ``freq`` would mistake
        # that pair for two separate pulses; keying off ``name`` keeps a lone swept
        # pulse intact.
        if isinstance(name, str):
            names_list = [name]
            freq_list = [freq]
        else:
            names_list = list(name)
            freq_list = list(freq)

        if self.test_flag != 'test':
            for nm, fr in zip(names_list, freq_list):
                for pulse in self.pulse_array_awg:
                    if pulse['name'] == nm:
                        pulse['frequency'] = fr
                        self.shift_count_awg = 1
                        break

        elif self.test_flag == 'test':
            for nm, fr in zip(names_list, freq_list):
                assert( nm in self.pulse_name_array_awg ), 'Pulse with the specified name is not defined'

                for pulse in self.pulse_array_awg:
                    if pulse['name'] == nm:
                        if pulse['function'] != 'WURST' and pulse['function'] != 'SECH/TANH':
                            temp_freq = fr.split(" ")
                            coef = temp_freq[1]
                            p_freq = float(temp_freq[0])
                            assert (coef == 'MHz'), 'Incorrect frequency dimension. Only MHz is possible'
                            assert(p_freq >= self.min_freq_awg), 'Frequency is lower than minimum available (' + str(self.min_freq_awg) +' MHz)'
                            assert(p_freq < self.max_freq_awg), 'Frequency is higher than maximum available (' + str(self.max_freq_awg) +' MHz)'
                        else:
                            temp_freq_st = fr[0].split(" ")
                            temp_freq_end = fr[1].split(" ")
                            coef_st = temp_freq_st[1]
                            coef_end = temp_freq_end[1]
                            p_freq_st = float(temp_freq_st[0])
                            p_freq_end = float(temp_freq_end[0])
                            assert (coef_st == 'MHz' and coef_end == 'MHz'), 'Incorrect frequency dimension. Only MHz is possible'
                            assert(p_freq_st >= self.min_freq_awg and p_freq_end >= self.min_freq_awg), 'Frequency is lower than minimum available (' + str(self.min_freq_awg) +' MHz)'
                            assert(p_freq_st < self.max_freq_awg and p_freq_end < self.max_freq_awg), 'Frequency is higher than maximum available (' + str(self.max_freq_awg) +' MHz)'

                        pulse['frequency'] = fr
                        self.shift_count_awg = 1
                        break

    def awg_redefine_amplitude(self, *, name, amplitude):
        """
        A function for redefining amplitude of the specified pulse.
        awg_redefine_phase(name = 'P0', amplitude = 50) changes amplitude of the 'P0' pulse to 50%.

        def func(*, name1, name2): defines a function without default values of key arguments
        """
        if self.test_flag != 'test':
            names_list = [name] if isinstance(name, str) else name
            amplitude_list = [amplitude] if isinstance(amplitude, str) else amplitude

            for name, ampl in zip(names_list, amplitude_list):

                for i, pulse in enumerate(self.pulse_array_awg):
                    if pulse['name'] == name:
                        pulse['amp'] = 100 / float(ampl)
                        self.shift_count_awg = 1
                        self.current_phase_index_awg = 0

        elif self.test_flag == 'test':
            names_list = [name] if isinstance(name, str) else name
            amplitude_list = [amplitude] if isinstance(amplitude, str) else amplitude

            for name, ampl in zip(names_list, amplitude_list):
                assert( name in self.pulse_name_array_awg ), 'Pulse with the specified name is not defined'
            
                for i, pulse in enumerate(self.pulse_array_awg):
                    if pulse['name'] == name:
                        assert( ( float(ampl) > 0 ) and (float(ampl) <= 100 ) ), 'Pulse amplitude should be in the range of 0-100%'

                        pulse['amp'] = 100 / float(ampl)
                        self.shift_count_awg = 1
                        self.current_phase_index_awg = 0

    def awg_redefine_phase(self, *, name, phase):
        """
        A function for redefining phase of the specified pulse.
        awg_redefine_phase(name = 'P0', phase = pi/2) changes phase of the 'P0' pulse to pi/2.
        The main purpose of the function phase cycling.

        def func(*, name1, name2): defines a function without default values of key arguments
        """

        if self.test_flag != 'test':
            names_list = [name] if isinstance(name, str) else name
            phase_list = [phase] if isinstance(phase, str) else phase

            for name, ph in zip(names_list, phase_list):

                for i, pulse in enumerate(self.pulse_array_awg):
                    if pulse['name'] == name:
                        pulse['phase'] = float(ph)
                        self.shift_count_awg = 1

        elif self.test_flag == 'test':
            names_list = [name] if isinstance(name, str) else name
            phase_list = [phase] if isinstance(phase, str) else phase

            for name, ph in zip(names_list, phase_list):
                assert( name in self.pulse_name_array_awg ), 'Pulse with the specified name is not defined'
            
                for i, pulse in enumerate(self.pulse_array_awg):
                    if pulse['name'] == name:
                        pulse['phase'] = float(ph)
                        self.shift_count_awg = 1

    def awg_redefine_delta_phase(self, *, name, delta_phase):
        """
        A function for redefining delta_phase of the specified pulse.
        awg_redefine_delta_phase(name = 'P0', delta_phase = pi/2) changes delta_phase of the 'P0' pulse to pi/2.
        The main purpose of the function is non-uniform sampling.

        def func(*, name1, name2): defines a function without default values of key arguments
        """
        if self.test_flag != 'test':
            names_list = [name] if isinstance(name, str) else name
            dphase_list = [delta_phase] if isinstance(delta_phase, str) else delta_phase

            for name, d_ph in zip(names_list, dphase_list):

                for i, pulse in enumerate(self.pulse_array_awg):
                    if pulse['name'] == name:
                        pulse['delta_phase'] = float(d_ph)
                        self.shift_count_awg = 1

        elif self.test_flag == 'test':
            names_list = [name] if isinstance(name, str) else name
            dphase_list = [delta_phase] if isinstance(delta_phase, str) else delta_phase

            for name, d_ph in zip(names_list, dphase_list):
                assert( name in self.pulse_name_array_awg ), 'Pulse with the specified name is not defined'
            
                for i, pulse in enumerate(self.pulse_array_awg):
                    if pulse['name'] == name:
                        pulse['delta_phase'] = float(d_ph)
                        self.shift_count_awg = 1

    def awg_add_phase(self, *, name, add_phase):
        """
        A function for adding a constant phase to the specified pulse.
        awg_add_phase(name = 'P0', add_phase = pi/2) changes the current phase of the 'P0' pulse 
        to the value of current_phase + pi/2.
        The main purpose of the function is phase cycling.

        def func(*, name1, name2): defines a function without default values of key arguments
        """
        
        if self.test_flag != 'test':
            names_list = [name] if isinstance(name, str) else name
            phase_list = [add_phase] if isinstance(add_phase, str) else add_phase

            for name, ph in zip(names_list, phase_list):

                for i, pulse in enumerate(self.pulse_array_awg):
                    if pulse['name'] == name:
                        pulse['phase'] += float(ph)
                        self.shift_count_awg = 1

        elif self.test_flag == 'test':
            names_list = [name] if isinstance(name, str) else name
            phase_list = [add_phase] if isinstance(add_phase, str) else add_phase

            for name, ph in zip(names_list, phase_list):
                assert( name in self.pulse_name_array_awg ), 'Pulse with the specified name is not defined'
            
                for i, pulse in enumerate(self.pulse_array_awg):
                    if pulse['name'] == name:
                        pulse['phase'] += float(ph)
                        self.shift_count_awg = 1

    def awg_redefine_length_increment(self, *, name, length_increment):
        """
        A function for redefining length increment of the specified pulse.
        awg_redefine_increment(name = 'P0', length_increment = '10 ns') changes length increment of the 'P0' pulse to '10 ns'.
        The main purpose of the function is non-uniform sampling.

        def func(*, name1, name2): defines a function without default values of key arguments
        """

        if self.test_flag != 'test':
            names_list = [name] if isinstance(name, str) else name
            len_increments_list = [length_increment] if isinstance(length_increment, str) else length_increment

            for name, l_inc in zip(names_list, len_increments_list):

                temp_length_increment = l_inc.split(" ")
                if len(temp_length_increment) < 2 or temp_length_increment[1] not in self.timebase_dict:
                    continue
                
                coef = self.timebase_dict[temp_length_increment[1]]
                p_length_increment_raw = coef * float(temp_length_increment[0])
                p_length_increment = self.round_to_closest(p_length_increment_raw, self.awg_grid_ns)
                
                if p_length_increment != p_length_increment_raw:
                    general.message(f"Pulse Length Increment of {p_length_increment_raw} is not divisible by 3.2. The closest available Pulse length Increment of {p_length_increment} ns is used")
                

                for i, pulse in enumerate(self.pulse_array_awg):
                    if pulse['name'] == name:
                        new_val = f"{p_length_increment} ns"
                        pulse['length_increment'] = new_val
                        self.increment_count_awg = 1

        elif self.test_flag == 'test':
            
            names_list = [name] if isinstance(name, str) else name
            len_increments_list = [length_increment] if isinstance(length_increment, str) else length_increment

            for name, l_inc in zip(names_list, len_increments_list):
                assert( name in self.pulse_name_array_awg ), 'Pulse with the specified name is not defined'

                temp_length_increment = l_inc.split(" ")
                if len(temp_length_increment) < 2 or temp_length_increment[1] not in self.timebase_dict:
                    assert( 1 == 2 ), 'Incorrect time dimension (s, ms, us, ns)'
                
                coef = self.timebase_dict[temp_length_increment[1]]
                p_length_increment_raw = coef * float(temp_length_increment[0])
                p_length_increment = self.round_to_closest(p_length_increment_raw, self.awg_grid_ns)
                
                if p_length_increment != p_length_increment_raw:
                    general.message(f"Pulse Length Increment of {p_length_increment_raw} is not divisible by 3.2. The closest available Pulse length Increment of {p_length_increment} ns is used")
                
                assert(round(remainder(p_length_increment, self.awg_grid_ns), 2) == 0), f'Pulse Length Increment should be divisible by {self.awg_grid_ns}'
                assert (p_length_increment >= 0 and p_length_increment < self.max_pulse_length_awg), 'Pulse Length Increment is longer than maximum available length or negative'
                assert(p_length_increment >= 0), 'Pulse Length Increment is a negative number'

                for i, pulse in enumerate(self.pulse_array_awg):
                    if pulse['name'] == name:
                        new_val = f"{p_length_increment} ns"
                        pulse['length_increment'] = new_val
                        self.increment_count_awg = 1

    def awg_shift(self, *pulses):
        """
        A function to shift the phase of the pulses for Single mode.
        Or the start of the pulses for Single Joined mode.
        The function directly affects the pulse_array.
        """
        if self.test_flag != 'test':
            self.shift_count_awg = 1
            self.current_phase_index_awg = 0

            if len(pulses) == 0:
                i = 0
                while i < len( self.pulse_array_awg ):
                    if float( self.pulse_array_awg[i]['delta_phase'] ) == 0.:
                        pass
                    else:
                        temp  = float( self.pulse_array_awg[i]['phase'] )
                        temp2 = float( self.pulse_array_awg[i]['delta_phase'] )

                        self.pulse_array_awg[i]['phase'] = temp + temp2
 
                    i += 1

            else:
                set_from_list = set(pulses)
                for element in set_from_list:
                    if element in self.pulse_name_array_awg:
                        pulse_index = self.pulse_name_array_awg.index(element)

                        if float( self.pulse_array_awg[pulse_index]['delta_phase'] ) == 0.:
                            pass

                        else:
                            temp = float( self.pulse_array_awg[pulse_index]['phase'] )
                            temp2 = float( self.pulse_array_awg[pulse_index]['delta_phase'] )
                                    
                            self.pulse_array_awg[pulse_index]['phase'] = temp + temp2

        elif self.test_flag == 'test':
            self.shift_count_awg = 1
            self.current_phase_index_awg = 0

            if len(pulses) == 0:
                i = 0
                while i < len( self.pulse_array_awg ):
                    if float( self.pulse_array_awg[i]['delta_phase'] ) == 0.:
                        pass
                    else:
                        temp = float( self.pulse_array_awg[i]['phase'] )
                        temp2 = float( self.pulse_array_awg[i]['delta_phase'] )

                        self.pulse_array_awg[i]['phase'] = temp + temp2
                        
                    i += 1

            else:
                set_from_list = set(pulses)
                for element in set_from_list:
                    if element in self.pulse_name_array_awg:
                        pulse_index = self.pulse_name_array_awg.index(element)

                        if float( self.pulse_array_awg[pulse_index]['delta_phase'] ) == 0.:
                            pass

                        else:
                            temp = float( self.pulse_array_awg[pulse_index]['phase'] )
                            temp2 = float( self.pulse_array_awg[pulse_index]['delta_phase'] )
                                    
                            self.pulse_array_awg[pulse_index]['phase'] = temp + temp2

                    else:
                        assert(1 == 2), "There is no pulse with the specified name"

    def awg_increment(self, *pulses):
        """
        A function to increment both the length and sigma of the pulses.
        The function directly affects the pulse_array.
        """
        if self.test_flag != 'test':
            if len(pulses) == 0:
                i = 0
                while i < len( self.pulse_array_awg ):
                    if float( self.pulse_array_awg[i]['length_increment'][:-3] ) == 0:
                        pass
                    else:
                        # convertion to ns
                        temp = self.pulse_array_awg[i]['length_increment'].split(' ')
                        if temp[1] in self.timebase_dict:
                            flag = self.timebase_dict[temp[1]]
                            d_length = (float(temp[0]))*flag
                            self.dac_window = int( self.dac_window + ceil(d_length / self.timebase_pulser) )

                        else:
                            pass

                        temp2 = self.pulse_array_awg[i]['length'].split(' ')
                        if temp2[1] in self.timebase_dict:
                            flag2 = self.timebase_dict[temp2[1]]
                            leng = (float(temp2[0]))*flag2
                        else:
                            pass

                        temp3 = self.pulse_array_awg[i]['sigma'].split(' ')
                        if temp3[1] in self.timebase_dict:
                            flag3 = self.timebase_dict[temp3[1]]
                            sigm = (float(temp3[0]))*flag3
                        else:
                            pass

                        if self.pulse_array_awg[i]['function'] == 'SINE':
                            self.pulse_array_awg[i]['length'] = str( leng + d_length ) + ' ns'
                            #self.pulse_array_awg[i]['sigma'] = str( sigm + d_length ) + ' ns'
                        elif self.pulse_array_awg[i]['function'] == 'GAUSS' or self.pulse_array_awg[i]['function'] == 'SINC':
                            ratio = leng/sigm
                            self.pulse_array_awg[i]['length'] = str( leng + ratio*d_length ) + ' ns'
                            self.pulse_array_awg[i]['sigma'] = str( sigm + d_length ) + ' ns'

                    i += 1

                self.increment_count_awg = 1
                self.current_phase_index_awg = 0

            else:
                set_from_list = set(pulses)
                for element in set_from_list:
                    if element in self.pulse_name_array_awg:
                        pulse_index = self.pulse_name_array_awg.index(element)

                        if float( self.pulse_array_awg[pulse_index]['length_increment'][:-3] ) == 0:
                            pass
                        else:
                            # convertion to ns
                            temp = self.pulse_array_awg[pulse_index]['length_increment'].split(' ')
                            if temp[1] in self.timebase_dict:
                                flag = self.timebase_dict[temp[1]]
                                d_length = (float(temp[0]))*flag
                                self.dac_window = int( self.dac_window + ceil(d_length / self.timebase_pulser) )
                            else:
                                pass

                            temp2 = self.pulse_array_awg[pulse_index]['length'].split(' ')
                            if temp2[1] in self.timebase_dict:
                                flag2 = self.timebase_dict[temp2[1]]
                                leng = (float(temp2[0]))*flag2
                            else:
                                pass

                            temp3 = self.pulse_array_awg[pulse_index]['sigma'].split(' ')
                            if temp3[1] in self.timebase_dict:
                                flag3 = self.timebase_dict[temp3[1]]
                                sigm = (float(temp3[0]))*flag3
                            else:
                                pass

                            if self.pulse_array_awg[pulse_index]['function'] == 'SINE':
                                self.pulse_array_awg[pulse_index]['length'] = str( leng + d_length ) + ' ns'
                                #self.pulse_array_awg[pulse_index]['sigma'] = str( sigm + d_length ) + ' ns'
                            elif self.pulse_array_awg[pulse_index]['function'] == 'GAUSS' or self.pulse_array_awg[i]['function'] == 'SINC':
                                ratio = leng/sigm
                                self.pulse_array_awg[pulse_index]['length'] = str( leng + ratio*d_length ) + ' ns'
                                self.pulse_array_awg[pulse_index]['sigma'] = str( sigm + d_length ) + ' ns'

                        self.increment_count_awg = 1
                        self.current_phase_index_awg = 0

        elif self.test_flag == 'test':

            if len(pulses) == 0:
                i = 0
                while i < len( self.pulse_array_awg ):
                    if float( self.pulse_array_awg[i]['length_increment'][:-3] ) == 0:
                        pass
                    else:
                        # convertion to ns
                        temp = self.pulse_array_awg[i]['length_increment'].split(' ')
                        if temp[1] in self.timebase_dict:
                            flag = self.timebase_dict[temp[1]]
                            d_length = (float(temp[0]))*flag
                            self.dac_window = int( self.dac_window + ceil(d_length / self.timebase_pulser) )
                        else:
                            assert(1 == 2), "Incorrect time dimension (ns, us, ms)"

                        temp2 = self.pulse_array_awg[i]['length'].split(' ')
                        if temp2[1] in self.timebase_dict:
                            flag2 = self.timebase_dict[temp2[1]]
                            leng = (float(temp2[0]))*flag2
                        else:
                            assert(1 == 2), "Incorrect time dimension (ns, us, ms)"

                        temp3 = self.pulse_array_awg[i]['sigma'].split(' ')
                        if temp3[1] in self.timebase_dict:
                            flag3 = self.timebase_dict[temp3[1]]
                            sigm = (float(temp3[0]))*flag3
                        else:
                            assert(1 == 2), "Incorrect time dimension (ns, us, ms)"
                        

                        if (self.pulse_array_awg[i]['function'] == 'GAUSS') or (self.pulse_array_awg[i]['function'] == 'SINC'):
                            ratio = leng/sigm
                        else:
                            ratio = 1

                        if ( leng + ratio*d_length ) <= self.max_pulse_length_awg:
                            if self.pulse_array_awg[i]['function'] == 'SINE':
                                self.pulse_array_awg[i]['length'] = str( leng + d_length ) + ' ns'
                                #self.pulse_array_awg[i]['sigma'] = str( sigm + d_length ) + ' ns'
                            elif self.pulse_array_awg[i]['function'] == 'GAUSS' or self.pulse_array_awg[i]['function'] == 'SINC':
                                #ratio = leng/sigm
                                self.pulse_array_awg[i]['length'] = str( leng + ratio*d_length ) + ' ns'
                                self.pulse_array_awg[i]['sigma'] = str( sigm + d_length ) + ' ns'
                        else:
                            assert(1 == 2), 'Exceeded maximum pulse length' + str(self.max_pulse_length_awg) + 'when increment the pulse'

                    i += 1

                self.increment_count_awg = 1
                self.current_phase_index_awg = 0

            else:
                set_from_list = set(pulses)
                for element in set_from_list:
                    if element in self.pulse_name_array_awg:

                        pulse_index = self.pulse_name_array_awg.index(element)
                        if float( self.pulse_array_awg[pulse_index]['length_increment'][:-3] ) == 0:
                            pass
                        else:
                            # convertion to ns
                            temp = self.pulse_array_awg[pulse_index]['length_increment'].split(' ')
                            if temp[1] in self.timebase_dict:
                                flag = self.timebase_dict[temp[1]]
                                d_length = (float(temp[0]))*flag
                                self.dac_window = int( self.dac_window + ceil(d_length / self.timebase_pulser) )

                            else:
                                assert(1 == 2), "Incorrect time dimension (ns, us, ms, s)"

                            temp2 = self.pulse_array_awg[pulse_index]['length'].split(' ')
                            if temp2[1] in self.timebase_dict:
                                flag2 = self.timebase_dict[temp2[1]]
                                leng = (float(temp2[0]))*flag2
                            else:
                                assert(1 == 2), "Incorrect time dimension (ns, us, ms, s)"
                            
                            temp3 = self.pulse_array_awg[pulse_index]['sigma'].split(' ')
                            if temp3[1] in self.timebase_dict:
                                flag3 = self.timebase_dict[temp3[1]]
                                sigm = (float(temp3[0]))*flag3
                            else:
                                assert(1 == 2), "Incorrect time dimension (ns, us, ms)"

                            if (self.pulse_array_awg[i]['function'] == 'GAUSS') or (self.pulse_array_awg[i]['function'] == 'SINC'):
                                ratio = leng/sigm
                            else:
                                ratio = 1

                            if ( leng + ratio*d_length ) <= self.max_pulse_length_awg:
                                if self.pulse_array_awg[pulse_index]['function'] == 'SINE':
                                    self.pulse_array_awg[pulse_index]['length'] = str( leng + d_length ) + ' ns'
                                    #self.pulse_array_awg[pulse_index]['sigma'] = str( sigm + d_length ) + ' ns'
                                elif self.pulse_array_awg[pulse_index]['function'] == 'GAUSS' or self.pulse_array_awg[i]['function'] == 'SINC':
                                    #ratio = leng/sigm
                                    self.pulse_array_awg[pulse_index]['length'] = str( leng + ratio*d_length ) + ' ns'
                                    self.pulse_array_awg[pulse_index]['sigma'] = str( sigm + d_length ) + ' ns'
                            else:
                                assert(1 == 2), 'Exceeded maximum pulse length' + str(self.max_pulse_length_awg) + 'when increment the pulse'

                        self.increment_count_awg = 1
                        self.current_phase_index_awg = 0

                    else:
                        assert(1 == 2), "There is no pulse with the specified name"

    def awg_pulse_reset(self, *pulses):
        """
        Reset all pulses to the initial state it was in at the start of the experiment.
        It does not update the AWG card, if you want to reset all pulses and and also update 
        the AWG card use the function awg_reset() instead.
        """
        if self.test_flag != 'test':
            
            if len(pulses) == 0:

                # free memory
                self.pulse_array_awg = deepcopy(self.pulse_array_init_awg)
                self.reset_count_awg = 0
                self.increment_count_awg = 0
                self.shift_count_awg = 0
                self.current_phase_index_awg = 0

                #gc.collect()
                self.update_counter_awg = 0

            else:
                set_from_list = set(pulses)
                for element in set_from_list:
                    if element in self.pulse_name_array_awg:
                        pulse_index = self.pulse_name_array_awg.index(element)

                        self.pulse_array_awg[pulse_index]['phase'] = self.pulse_array_init_awg[pulse_index]['phase']
                        self.pulse_array_awg[pulse_index]['length'] = self.pulse_array_init_awg[pulse_index]['length']
                        self.pulse_array_awg[pulse_index]['sigma'] = self.pulse_array_init_awg[pulse_index]['sigma']

                        self.reset_count_awg = 0
                        self.increment_count_awg = 0
                        self.shift_count_awg = 0

        elif self.test_flag == 'test':
            if len(pulses) == 0:
                self.pulse_array_awg = deepcopy(self.pulse_array_init_awg)
                self.reset_count_awg = 0
                self.increment_count_awg = 0
                self.shift_count_awg = 0
                self.current_phase_index_awg = 0

                # free memory                
                #gc.collect()
                self.update_counter_awg = 0

            else:
                set_from_list = set(pulses)
                for element in set_from_list:
                    if element in self.pulse_name_array_awg:
                        pulse_index = self.pulse_name_array_awg.index(element)

                        self.pulse_array_awg[pulse_index]['phase'] = self.pulse_array_init_awg[pulse_index]['phase']
                        self.pulse_array_awg[pulse_index]['length'] = self.pulse_array_init_awg[pulse_index]['length']
                        self.pulse_array_awg[pulse_index]['sigma'] = self.pulse_array_init_awg[pulse_index]['sigma']

                        self.reset_count_awg = 0
                        self.increment_count_awg = 0
                        self.shift_count_awg = 0

    def awg_amplitude(self, *amplitude):
        """
        Set or query amplitude of the channel;
        Input: awg_amplitude('CH0', '260'); amplitude is in mV
        awg_amplitude('CH0', '260', 'CH1', '260')
        Default: CH0 - 260 mV; CH1 - 260 mV (full scale);
        Output: '260 mV'
        """
        if self.test_flag != 'test':
            self.setting_change_count_awg = 1

            if len(amplitude) == 2:
                ch = str(amplitude[0])
                ampl = int(amplitude[1])
                if ch == 'CH0':
                    self.amplitude_0_awg = ampl
                elif ch == 'CH1':
                    self.amplitude_1_awg = ampl
            
            elif len(amplitude) == 4:
                ch1 = str(amplitude[0])
                ampl1 = int(amplitude[1])
                ch2 = str(amplitude[2])
                ampl2 = int(amplitude[3])
                if ch1 == 'CH0':
                    self.amplitude_0_awg = ampl1
                elif ch1 == 'CH1':
                    self.amplitude_1_awg = ampl1
                if ch2 == 'CH0':
                    self.amplitude_0_awg = ampl2
                elif ch2 == 'CH1':
                    self.amplitude_1_awg = ampl2

            elif len(amplitude) == 1:
                ch = str(amplitude[0])
                if ch == 'CH0':
                    return str(self.amplitude_0_awg) + ' mV'
                elif ch == 'CH1':
                    return str(self.amplitude_1_awg) + ' mV'

        elif self.test_flag == 'test':
            self.setting_change_count_awg = 1

            if len(amplitude) == 2:
                ch = str(amplitude[0])
                ampl = int(amplitude[1])
                assert(ch == 'CH0' or ch == 'CH1'), "Incorrect channel; Should be CH0 or CH1"
                assert( ampl >= self.amplitude_min_awg and ampl <= self.amplitude_max_awg ), "Incorrect amplitude; Should be 10 <= amplitude <= 260"
                if ch == 'CH0':
                    self.amplitude_0_awg = ampl
                elif ch == 'CH1':
                    self.amplitude_1_awg = ampl
            
            elif len(amplitude) == 4:
                ch1 = str(amplitude[0])
                ampl1 = int(amplitude[1])
                ch2 = str(amplitude[2])
                ampl2 = int(amplitude[3])
                assert(ch1 == 'CH0' or ch1 == 'CH1'), "Incorrect channel 1; Should be CH0 or CH1"
                assert( ampl1 >= self.amplitude_min_awg and ampl1 <= self.amplitude_max_awg ), "Incorrect amplitude 1; Should be 10 <= amplitude <= 260"
                assert(ch2 == 'CH0' or ch2 == 'CH1'), "Incorrect channel 2; Should be CH0 or CH1"
                assert( ampl2 >= self.amplitude_min_awg and ampl2 <= self.amplitude_max_awg ), "Incorrect amplitude 2; Should be 10 <= amplitude <= 260"
                if ch1 == 'CH0':
                    self.amplitude_0_awg = ampl1
                elif ch1 == 'CH1':
                    self.amplitude_1_awg = ampl1
                if ch2 == 'CH0':
                    self.amplitude_0_awg = ampl2
                elif ch2 == 'CH1':
                    self.amplitude_1_awg = ampl2

            elif len(amplitude) == 1:
                ch1 = str(amplitude[0])
                assert(ch1 == 'CH0' or ch1 == 'CH1'), "Incorrect channel; Should be CH0 or CH1"
                if ch1 == 'CH0':
                    return str(self.amplitude_0_awg) + ' mV'
                elif ch1 == 'CH1':
                    return str(self.amplitude_1_awg) + ' mV'
            else:
                assert( 1 == 2 ), 'Incorrect arguments'

    def awg_iq_correction(self, *state):
        """
        Enable, disable or query the transmit I/Q correction;
        Applies the per-IF CH1 phase / CH1-CH0 ratio table from PB_Insys_DAC_config.ini
        at each tone pulse's frequency and, sample by sample, at the instantaneous frequency
        of WURST and SECH/TANH chirps, never raising a channel above its set amplitude;
        the table covers both signs of the frequency (-400 ... 400 MHz).
        Input: awg_iq_correction('On'); awg_iq_correction('Off')
        Default: iq_cal_enable from the config file;
        Output: 'On'
        """
        if self.test_flag != 'test':
            self.setting_change_count_awg = 1

            if len(state) == 1:
                self.iq_cal_on_awg = ( str(state[0]) == 'On' )
            elif len(state) == 0:
                return 'On' if self.iq_cal_on_awg else 'Off'

        elif self.test_flag == 'test':
            self.setting_change_count_awg = 1

            if len(state) == 1:
                assert( str(state[0]) == 'On' or str(state[0]) == 'Off' ), "Incorrect state; Should be 'On' or 'Off'"
                self.iq_cal_on_awg = ( str(state[0]) == 'On' )
            elif len(state) == 0:
                return 'On' if self.iq_cal_on_awg else 'Off'
            else:
                assert( 1 == 2 ), 'Incorrect arguments'

    def _iq_cal_awg(self, freq_mhz):
        """Return (dphase_rad, s0, s1) of the transmit I/Q correction at freq_mhz (scalar or array); s0, s1 <= 1."""
        f = np.asarray(freq_mhz, dtype = float)
        if not self.iq_cal_on_awg or len(self.iq_cal_freq_awg) == 0:
            return np.zeros_like(f), np.ones_like(f), np.ones_like(f)
        dphase = np.interp(f, self.iq_cal_freq_awg, self.iq_cal_dphase_awg)
        r = np.interp(f, self.iq_cal_freq_awg, self.iq_cal_ratio_awg)
        if self.iq_cal_freq_awg[0] > 0:
            dphase = np.where(f < 0, 0.0, dphase)
            r = np.where(f < 0, 1.0, r)
        return dphase, np.minimum(1.0, 1.0 / r), np.minimum(1.0, r)

    def awg_test_flag(self, flag):
        """
        A special function for AWG Control module
        It runs TEST mode
        """
        self.test_flag = flag
        self.test_amplitude_awg = '250 mV'

    def awg_pulse_list(self):
        """
        Function for saving a pulse list from 
        the script into the header of the experimental data
        """
        pulse_list_mod = ''
        pulse_list_mod = pulse_list_mod + 'AWG amplitude (CH0, CH1): ' + str( self.awg_amplitude('CH0') ) + '; ' + str( self.awg_amplitude('CH1') ) + '\n'

        for element in self.pulse_array_awg:
            pulse_list_mod = pulse_list_mod + str(element) + '\n'

        return pulse_list_mod

    def awg_visualize(self):
        """
        A function for buffer visualization
        """
        if self.test_flag != 'test':
            
            self.channel_1 , self.channel_2 = self.define_buffer_single_joined_awg()
            xs = ( round( 1000 / self.sample_rate_awg, 1 ) ) * np.arange(len(self.channel_1))
            general.plot_1d('DAC buffer', xs, (self.channel_1.real, self.channel_2.real), label = 'ch')
        
        elif self.test_flag == 'test':
            
            self.channel_1 , self.channel_2 = self.define_buffer_single_joined_awg()
            xs = ( round( 1000 / self.sample_rate_awg, 1 ) ) * np.arange(len(self.channel_1))
            general.plot_1d('DAC buffer', xs, (self.channel_1.real, self.channel_2.real), label = 'ch')

    def awg_correction(self, only_pi_half = 'True', coef_array = [1, 0, 0, 1, 0, 0, 1, 0, 0, 1], low_level = 16, limit = 23, \
                       model = 'measured', f0 = 9700, q_factor = 88, phase_correction = 'False', \
                       meas_freq = None, meas_H = None, lo = None):
        """
        Resonator-profile predistortion of swept (WURST / sech-tanh) AWG pulses.

        model = 'measured' : amplitude correction from the measured resonator
                             response. When a measured complex transfer is given
                             (meas_freq, meas_H) it uses both magnitude (1/|H|)
                             AND phase (+angle(H), the LO - RF sign); otherwise it
                             falls back to the triple-Lorentzian magnitude-only
                             fit in coef_array with phase left untouched.
        model = 'ideal'    : amplitude (1/|H|) and, when phase_correction == 'True',
                             phase (+angle(H), the sign for an LO - RF / lower-
                             sideband bridge) from an ideal RLC resonator with
                             centre f0 (MHz) and loaded Q = q_factor.

        lo : synthesizer frequency (MHz). Sample frequencies are lo - IF, so
             f0 may sit off the band centre; None places the LO at f0.

        meas_freq / meas_H : optional measured complex transfer for the 'measured'
                             model. meas_freq is the absolute microwave frequency
                             (MHz) of each point; meas_H is the complex transfer
                             (e.g. a VNA S21 sweep). Magnitude and unwrapped phase
                             are interpolated per sample onto the chirp frequency,
                             so the real (non-Lorentzian) ripple AND dispersion
                             are corrected. Out-of-band samples clamp to the
                             nearest measured point.

        only_pi_half = 'True' restricts the correction to the high-amplitude
        (pi) pulses (pulse_amp > 1); 'False' applies it to every swept pulse.
        low_level / limit clamp the minimum effective B1 (their ratio caps the
        amplitude boost).
        """
        self.bl_awg = coef_array[0]
        self.a1_awg = coef_array[1]
        self.x1_awg = coef_array[2]
        self.w1_awg = coef_array[3]
        self.a2_awg = coef_array[4]
        self.x2_awg = coef_array[5]
        self.w2_awg = coef_array[6]
        self.a3_awg = coef_array[7]
        self.x3_awg = coef_array[8]
        self.w3_awg = coef_array[9]

        if only_pi_half == 'True':
            self.pi2flag_awg = 1
        else:
            self.pi2flag_awg = 0

        self.cor_model_awg = 'ideal' if str(model).lower().startswith('ideal') else 'measured'
        self.f0_awg = float(f0)
        self.q_awg = float(q_factor)
        self.lo_awg = None if lo is None else float(lo)
        self.phase_cor_awg = 1 if phase_correction == 'True' else 0
        self.cor_enable_awg = 1
        self.cor_version_awg += 1

        # measured complex transfer (used by the 'measured' model when supplied):
        # both magnitude and phase are applied; without it the triple-Lorentzian
        # magnitude-only fit above is used.
        if meas_H is not None and meas_freq is not None and len(np.atleast_1d(meas_freq)) >= 2:
            self.meas_freq_awg = np.asarray(meas_freq, dtype = float)
            self.meas_H_awg = np.asarray(meas_H, dtype = complex)
        else:
            self.meas_freq_awg = None
            self.meas_H_awg = None

        # in MHz
        # limit minimum B1
        # 16 MHz is the value for MD3 at +-150 MHz around the center
        # 23 MHz is an arbitrary limit; around 210 MHz width
        self.low_level_awg = low_level
        self.limit_awg = limit

    def awg_correction_off(self):
        """Disable resonator-profile correction (swept pulses sent as programmed)."""
        self.cor_enable_awg = 0
        self.cor_version_awg += 1

    def awg_resonator_correction(self, length, x_mean, pulse_start, f_start, f_end, pulse_amp):
        """Per-sample amplitude (c) and phase (ph_cor) predistortion for one swept pulse.

        Returns (c, ph_cor): ``c`` is a length-``length`` amplitude factor (or the
        scalar ``1.0`` when this pulse is excluded) and ``ph_cor`` is a phase array
        in radians (or the scalar ``0.0``). Maps each sample to its absolute
        microwave frequency (lo - IF, LO - RF bridge), then applies either the
        measured profile or the ideal RLC response.
        """
        length = int(length)
        if self.cor_enable_awg == 0 or length < 1:
            return 1.0, 0.0

        freq_sweep = f_end - f_start
        m_p = x_mean - pulse_start
        # sample offset from the band centre, flipped (LO - RF: high freq first);
        # rel_freq is the instantaneous sweep frequency relative to the band centre.
        rel_freq = np.flip(np.arange(0, length) - m_p) * freq_sweep / length

        # absolute microwave frequency of each sample, lower sideband: lo - IF
        lo = self.f0_awg if self.lo_awg is None else self.lo_awg
        abs_freq = lo - (f_start + freq_sweep * np.arange(length) / length)

        ph_cor = 0.0
        if self.cor_model_awg == 'ideal':
            H = 1.0 / (1.0 + 1j * self.q_awg * (abs_freq / self.f0_awg - self.f0_awg / abs_freq))
            amp = 1.0 / np.abs(H)
            c = amp / amp[0]
            if self.phase_cor_awg == 1:
                # + angle(H) for an LO - RF (lower-sideband) bridge; referenced to
                # the pulse start so no constant phase is introduced.
                ph_cor = np.angle(H)
                ph_cor = ph_cor - ph_cor[0]
        elif self.meas_H_awg is not None:
            # measured complex transfer: interpolate |H| and unwrapped phase onto
            # each sample's absolute MW frequency. Same convention as the ideal
            # branch -- amplitude 1/|H|, phase +angle(H) for the LO - RF bridge,
            # both referenced to the pulse start.
            order = np.argsort(self.meas_freq_awg)
            fm = self.meas_freq_awg[order]
            mag_m = np.abs(self.meas_H_awg)[order]
            ph_m = np.unwrap(np.angle(self.meas_H_awg))[order]
            mag = np.interp(abs_freq, fm, mag_m)    # out-of-band clamps to nearest
            ph = np.interp(abs_freq, fm, ph_m)
            c = 1.0 / mag
            c = c / c[0]
            ph_cor = ph - ph[0]
        else:
            c = 1.0 / self.triple_lorentzian(rel_freq, self.bl_awg, self.a1_awg, self.x1_awg, \
                    self.w1_awg, self.a2_awg, self.x2_awg, self.w2_awg, self.a3_awg, self.x3_awg, self.w3_awg)
            c = c / c[0]

        # clamp minimum B1 and renormalise (caps the amplitude boost)
        c[c > self.low_level_awg / self.limit_awg] = self.low_level_awg / self.limit_awg
        c = c / c[0]

        # scope: with pi2flag the correction touches only the high-amplitude (pi) pulses
        if self.pi2flag_awg == 1 and int(pulse_amp) <= 1:
            return 1.0, 0.0
        return c, ph_cor

    def awg_clear(self):
        """
        A special function for AWG Control module
        It clear self.pulse_array_awg and other status flags
        """
        self.pulse_array_awg = []
        self.phase_array_length = []
        self.phase_array_length_0_awg = []
        self.phase_array_length_1_awg = []
        self.pulse_name_array_awg = []
        self.pulse_array_init_awg = []
        self.pulse_ch0_array_awg = []
        self.pulse_ch1_array_awg = []
        
        self.reset_count_awg = 0
        self.shift_count_awg = 0
        self.increment_count_awg = 0
        self.setting_change_count_awg = 0
        self.state_awg = 0
        self.current_phase_index_awg = 0

    def awg_clear_pulses(self):
        """
        A special function for clearing pulses and flags
        when the card is opened
        """
        self.pulse_array_awg = []
        self.phase_array_length = []
        self.phase_array_length_0_awg = []
        self.phase_array_length_1_awg = []
        self.pulse_name_array_awg = []
        self.pulse_array_init_awg = []
        self.pulse_ch0_array_awg = []
        self.pulse_ch1_array_awg = []
        
        self.reset_count_awg = 0
        self.shift_count_awg = 0
        self.increment_count_awg = 0
        self.setting_change_count_awg = 0
        self.state_awg = 1
        self.current_phase_index_awg = 0

    ####################AUX#####################
    def gen_2d_array_from_buffer(self, data, adc_window, p, ph, live_mode,
                                 skip_redundant=False):
        """
        v5 streaming parser. Parses one driver-buffer worth of int32 data
        IN PLACE into self.data_raw / self.count_nip (no per-buffer
        intermediate allocation), with vectorised per-nid grouping.

        v5 changes: (1) a non-empty tail_carry no longer triggers a
        whole-buffer np.concatenate — only the boundary packet is completed
        and processed separately, the rest of the buffer is parsed as a
        zero-copy view; (2) with dec_coef > 1 the payloads are dec-summed
        while accumulating (decimate-on-accumulate, see
        _process_packet_stream), shrinking data_raw and the finalize by the
        decimation factor.

        Fixes carried from the v3 -> v4 hardware-test cycles:
          1. Slice `data` to data[:int(nStrmBufSizeb_brd/4)] — the c_int
             driver buffer is over-allocated 4x and the trailing 3/4 is
             zero padding (description.txt). v1 encodes this via
             `ind = np.append(ind, [int(nStrmBufSizeb_brd/4)])` (the line
             this function used to start with). Without the slice the
             parser would carry zero padding as tail_carry and the next
             buffer would fail to parse.
          2. HEADER_SIG-search when tail_carry is empty — handles
             live-mode streaming continuation (data may start mid-
             packet on a continuation from the previous buffer; live-
             mode discards tail_carry per call, so we have to re-anchor
             on the first header).
          3. HEADER_SIG-check on leftover — only retain leftover as
             tail_carry if it actually starts with HEADER_SIG. Otherwise
             it's intra-data-portion padding and gets dropped.

        skip_redundant=False (default): every parsed packet is summed
            into the running average — correct on-board-averaging
            semantics, lowest noise.
        skip_redundant=True: matches the old gen_2d_array_from_buffer2
            semantics. Within each contiguous run of consecutive same-
            nid packets (carry across buffer boundaries via
            self._last_processed_nid) only the FIRST packet is
            accumulated; the rest are dropped.

        Returns (lo_nid, hi_nid) — the inclusive range of nids touched
        in this call, or (None, None) if no complete packets were
        processed.
        """
        self.buffer_ready = 1
        full_adc = adc_window * 16
        pkt_size = full_adc + 8
        total_points = p * ph

        # Fix 1: slice to the data portion (the rest is zero padding).
        data_len = int(self.nStrmBufSizeb_brd / 4)
        if data.size > data_len:
            data = data[:data_len]

        if self.tail_carry.size:
            # v5: complete ONLY the boundary packet (tail_carry is always
            # the head of a packet, < pkt_size) with the first ints of this
            # buffer and process it separately; the rest of the buffer is
            # then parsed as a zero-copy view. This replaces the former
            # np.concatenate((tail_carry, data)) which copied the whole
            # ~2 MB buffer on every call (~0.4 ms/buffer).
            tail = self.tail_carry
            self.tail_carry = np.empty(0, dtype=np.int32)
            need = pkt_size - tail.size
            if need > data.size:
                # Buffer shorter than the rest of one packet: keep carrying.
                self.tail_carry = np.concatenate((tail, data))
                return None, None
            head = np.concatenate((tail, data[:need]))
            lo1, hi1 = self._process_packet_stream(
                head, full_adc, pkt_size, total_points, skip_redundant)
            # head is exactly one packet, so _process_packet_stream left
            # tail_carry empty; parsing continues at the next packet.
            data = data[need:]
            if data.size == 0:
                return lo1, hi1
            lo2, hi2 = self._process_packet_stream(
                data, full_adc, pkt_size, total_points, skip_redundant)
            if lo1 is None:
                return lo2, hi2
            if lo2 is None:
                return lo1, hi1
            return min(lo1, lo2), max(hi1, hi2)

        # Fix 2: when tail_carry is empty the buffer may start mid-
        # packet (live-mode streaming continuation, OR the very first
        # exp-mode call where data does start with a header — argmax
        # is 0 in that case). Anchor parsing on the first HEADER_SIG.
        if data.size == 0:
            return None, None
        is_hdr = data == _HEADER_SIG
        first = int(np.argmax(is_hdr))
        if not is_hdr[first]:
            return None, None
        if first > 0:
            data = data[first:]

        return self._process_packet_stream(
            data, full_adc, pkt_size, total_points, skip_redundant)

    def _process_packet_stream(self, stream, full_adc, pkt_size, total_points,
                               skip_redundant):
        """
        Vectorised core of gen_2d_array_from_buffer: parse one contiguous
        int32 stream of whole packets, accumulate into self.data_raw /
        self.count_nip in place, and set self.tail_carry from the leftover.
        Returns the touched (lo_nid, hi_nid), or (None, None).
        """
        n_complete = len(stream) // pkt_size
        if n_complete == 0:
            # Stream shorter than one packet — only worth carrying if it
            # looks like the head of a packet.
            if stream.size > 0 and stream[0] == _HEADER_SIG:
                self.tail_carry = stream.copy()
            else:
                self.tail_carry = np.empty(0, dtype=np.int32)
            return None, None

        pkts = stream[:n_complete * pkt_size].reshape(n_complete, pkt_size)

        # Header validation in one vectorised op. Trailing zero-padding
        # at the end of an under-filled data portion shows up as a row
        # whose first int32 isn't HEADER_SIG. Truncate at the first.
        hdr_match = pkts[:, 0] == _HEADER_SIG
        if not hdr_match.all():
            n_complete = int(np.argmax(~hdr_match))
            pkts = pkts[:n_complete]

        # Fix 3: leftover is either the head of the next packet
        # (streaming model: packets pack across the data-portion boundary
        # into the next buffer's data portion) OR intra-data-portion
        # under-fill padding. HEADER_SIG => carry; anything else => drop.
        leftover = stream[n_complete * pkt_size:]
        if leftover.size > 0 and leftover[0] == _HEADER_SIG:
            self.tail_carry = leftover.copy()
        else:
            self.tail_carry = np.empty(0, dtype=np.int32)

        if n_complete == 0:
            return None, None

        # Extract nids in one vectorised slice (was an int.from_bytes
        # Python call per packet in v1).
        nids_all = pkts[:, 2].astype(np.intp)
        in_range = (nids_all >= 0) & (nids_all < total_points)
        if in_range.all():
            nids = nids_all
            payloads = pkts[:, 8:]
        else:
            nids = nids_all[in_range]
            payloads = pkts[in_range, 8:]

        if nids.size == 0:
            return None, None

        # Optional: dedup consecutive same-nid packets (v2 semantics).
        # Compares each nid with the previous one (carried from prev
        # buffer via self._last_processed_nid) — drops every packet
        # that repeats the immediately-preceding nid, keeping only the
        # first of each run.
        if skip_redundant:
            prev_nids = np.concatenate(
                ([self._last_processed_nid], nids[:-1]))
            keep = nids != prev_nids
            if not keep.all():
                nids = nids[keep]
                payloads = payloads[keep]
            if nids.size == 0:
                # Whole buffer was a continuation of the previous run.
                return None, None

        # Remember whether this nid block is untouched so far (first scan):
        # count_nip[nid] == 0 implies the data_raw block is still all
        # zeros, so the accumulate below can ASSIGN instead of ADD,
        # saving one full read pass over the accumulator.
        fresh = not self.count_nip[int(nids[0]):int(nids[-1]) + 1].any()

        # count_nip += bincount of nids in this buffer (one numpy call).
        self.count_nip += np.bincount(
            nids, minlength=total_points).astype(np.int32)

        # data_raw[nid] += per-nid sum of this stream's payloads.
        # v5 decimate-on-accumulate: with dec_coef > 1 the accumulator
        # stores dec-SUMMED samples (int64, allocated in
        # digitizer_get_curve; layout locked as self._acc_dec), so both
        # data_raw and every later finalize pass shrink by the decimation
        # factor. The group sum is done as `dec` strided adds — several
        # times faster than a middle-axis reshape().sum() in numpy.
        dec = getattr(self, '_acc_dec', 1)
        acc_adc = full_adc // dec         # values stored per nid
        d = np.diff(nids)
        if d.size == 0 or (d == 1).all():
            # Standard experiment-mode stream: strictly consecutive nids,
            # one packet each — a single vectorised block add into the
            # contiguous data_raw range (no masks, no fancy-index copies).
            n0 = int(nids[0])
            dst = self.data_raw[n0 * acc_adc:(n0 + nids.size) * acc_adc]
            if dec == 1:
                dst = dst.reshape(nids.size, full_adc)
                if fresh:
                    dst[...] = payloads
                else:
                    dst += payloads
            else:
                # [I Q I Q ...] interleaving: group `dec` consecutive
                # complex samples per channel.
                dst = dst.reshape(nids.size, acc_adc // 2, 2)
                p4 = payloads.reshape(nids.size, acc_adc // 2, dec, 2)
                if fresh:
                    dst[...] = p4[:, :, 0, :]
                    for k in range(1, dec):
                        dst += p4[:, :, k, :]
                else:
                    for k in range(dec):
                        dst += p4[:, :, k, :]
        else:
            # Repeated / non-consecutive nids (live mode, multi-packet
            # runs): a stream holds few unique nids, so iterating unique
            # nids and summing the sub-mask is much faster than a
            # per-packet Python loop (and than reduceat on strided rows).
            unique_nids, inverse = np.unique(nids, return_inverse=True)
            for k in range(unique_nids.size):
                nid = int(unique_nids[k])
                mask = inverse == k
                row = payloads[mask].sum(axis=0, dtype=self.data_raw.dtype)
                acc = self.data_raw[nid * acc_adc:(nid + 1) * acc_adc]
                if dec == 1:
                    acc += row
                else:
                    acc = acc.reshape(acc_adc // 2, 2)
                    p3 = row.reshape(acc_adc // 2, dec, 2)
                    for j in range(dec):
                        acc += p3[:, j, :]

        self.N_IP = int(nids.max())
        self._last_processed_nid = int(nids[-1])
        return int(nids.min()), self.N_IP

    def overflow_check(self, BufNum, BufTot, BufCnt, StreamBufTot):
        """
        Buffer Overflow
        """
        if ( BufTot > ( BufNum ) ): 
            general.message(f"overflow error nBufToClcNum = {BufTot}")
            #general.message(f"BufCnt = {BufCnt}")
            #general.message(f"nStrmBufTotalCnt = {StreamBufTot}" )
            BufTot = BufTot % BufNum
            #BufTot = 1
            
        return BufTot

    def time_to_ticks_pulser(self, time_str):
        """
        Convert a '<float> <unit>' time string to pulser clock ticks
        (3.2 ns grid, ceil-rounded). The unit is taken from the last two
        characters ('ns' / 'us' / 'ms'), replicating the historical
        suffix parsing of convertion_to_numpy_pulser()
        """
        unit = time_str[-2:]
        if unit == 'ns':
            return int( ceil(round( float(time_str[:-3]) / self.timebase_pulser, 1) ) )
        elif unit == 'us':
            return int( ceil(round( float(time_str[:-3]) * 1000 / self.timebase_pulser, 1) ) )
        elif unit == 'ms':
            return int( ceil(round( float(time_str[:-3]) * 1000000 / self.timebase_pulser, 1) ) )
        elif unit == 's':
            return int( ceil(round( float(time_str[:-3]) * 1000000000 / self.timebase_pulser, 1) ) )

    def convertion_to_numpy_pulser(self, p_array):
        """
        Convertion of the pulse_array_pulser into numpy array in the form of
        [channel_number, start, end, delta_start, length_increment]
        channel_number is an integer: ch, where ch from self.channel_dict
        start is a pulse start in a pulser self.clock sample rate
        end is a pulse end in a pulser self.clock sample rate
        delta_start is a pulse delta_start in a pulser self.clock sample rate
        length_increment is a pulse length_increment in a pulser self.clock sample rate
        The numpy array is shifted (250 ns) and sorted according to channel number
        """
        if self.test_flag != 'test':
            i = 0
            pulse_temp_array = []
            num_pulses = len( p_array )
            while i < num_pulses:
                # get channel number
                ch = p_array[i]['channel']
                if ch in self.channel_dict_pulser:
                    ch_num = self.channel_dict_pulser[ch]

                # get start
                #mod
                if (ch != 'AWG'):# and (ch != 'SYNT2'):
                    st = p_array[i]['start']
                else:
                    # shift AWG pulse to get RECT_AWG
                    st = self.change_pulse_settings_pulser(p_array[i]['start'], -self.rect_awg_switch_delay_pulser)
                    self.awg_pulses_pulser = 1

                # get length
                #mod
                if (ch != 'AWG'):# and (ch != 'SYNT2'):
                    leng = p_array[i]['length']
                else:
                    # shift AWG pulse to get RECT_AWG
                    leng = self.change_pulse_settings_pulser(p_array[i]['length'], self.rect_awg_switch_delay_pulser + self.rect_awg_delay_pulser)
                    self.awg_pulses_pulser = 1

                if ch == 'TRIGGER_AWG':
                    # gate = floor(start)..ceil(start + length) ticks, so a
                    # sub-tick (0.8 ns grid) start stays covered by the gate;
                    # on the 3.2 ns grid this equals the ceil/ceil path below
                    st_time, t1, k_pad = self._trigger_gate_ticks(st, leng)
                    leng_time = t1 - st_time
                elif ch == 'DETECTION':
                    # ADC window: floor a (possibly sub-tick) start, keep the
                    # historical length; the residue*0.8 ns content shift is
                    # corrected at readout (_window_sum / _align_det_rows)
                    st_time = int(round(self.time_to_ns_pulser(st) * self.sample_rate_awg / 1000)) // 4
                    leng_time = self.time_to_ticks_pulser(leng)
                else:
                    st_time = self.time_to_ticks_pulser(st)
                    leng_time = self.time_to_ticks_pulser(leng)

                # delta_start and length_increment are not part of the
                # [channel, start, end] rows built below, so they are
                # intentionally not parsed here (they used to be parsed
                # and discarded)

                # creating converted array
                # in terms of bits the number of channel is 2**(ch_num - 1)
                #pulse_temp_array.append( (2**(ch_num), st_time, st_time + leng_time, delta_start, length_increment) )
                pulse_temp_array.append( (2**(ch_num), st_time + self.constant_shift_pulser, self.constant_shift_pulser + st_time + leng_time) )

                i += 1

            # should be sorted according to channel number for corecct splitting into subarrays
            return np.asarray(sorted(pulse_temp_array, key = lambda x: int(x[0])), dtype = np.int64)

        elif self.test_flag == 'test':
            i = 0

            pulse_temp_array = []
            num_pulses = len( p_array )

            while i < num_pulses:
                # get channel number
                ch = p_array[i]['channel']
                if ch in self.channel_dict_pulser:
                    ch_num = self.channel_dict_pulser[ch]

                # get start
                #mod
                if (ch != 'AWG'):# and (ch != 'SYNT2'):
                    st = p_array[i]['start']
                else:
                    st = self.change_pulse_settings_pulser(p_array[i]['start'], -self.rect_awg_switch_delay_pulser)
                    self.awg_pulses_pulser = 1

                # get length
                #mod
                if (ch != 'AWG'):# and (ch != 'SYNT2'):
                    leng = p_array[i]['length']
                else:
                    # shift AWG pulse to get RECT_AWG
                    leng = self.change_pulse_settings_pulser(p_array[i]['length'], self.rect_awg_switch_delay_pulser + self.rect_awg_delay_pulser)
                    self.awg_pulses_pulser = 1

                if ch == 'TRIGGER_AWG':
                    # gate = floor(start)..ceil(start + length) ticks (see
                    # the non-test branch)
                    st_time, t1, k_pad = self._trigger_gate_ticks(st, leng)
                    leng_time = t1 - st_time
                elif ch == 'DETECTION':
                    # ADC window: floored sub-tick start (see non-test branch)
                    st_time = int(round(self.time_to_ns_pulser(st) * self.sample_rate_awg / 1000)) // 4
                    leng_time = self.time_to_ticks_pulser(leng)
                else:
                    st_time = self.time_to_ticks_pulser(st)
                    leng_time = self.time_to_ticks_pulser(leng)

                # delta_start and length_increment are not part of the
                # [channel, start, end] rows built below, so they are
                # intentionally not parsed here (they used to be parsed
                # and discarded)

                # creating converted array
                # in terms of bits the number of channel is 2**(ch_num - 1)
                pulse_temp_array.append( (2**(ch_num), self.constant_shift_pulser + st_time, self.constant_shift_pulser + st_time + leng_time ) )

                i += 1

            # should be sorted according to channel number for corecct splitting into subarrays
            return np.asarray(sorted(pulse_temp_array, key = lambda x: int(x[0])), dtype = np.int64)

    def splitting_acc_to_channel_pulser(self, np_array):
        """
        A function that splits pulse array into
        several array that have the same channel
        I.E. [[1, 10, 100], [8, 100, 40], [8, 200, 20], [8, 300, 20] 
        -> [array([[1, 10, 100]]) , array([[8, 100, 40], [8, 200, 20], [8, 300, 20]])]
        Input array should be sorted

        RECT_AWG pulses are combined with MW pulses in the same array, since for
        both of them AMP_ON and LNA_PROTECT pulses are needed
        """
        if self.test_flag != 'test':
            # according to 0 element (channel number)
            answer = np.split(np_array, np.where(np.diff(np_array[:,0]))[0] + 1)

            # to save time if there is no AWG pulses
            if self.awg_pulses_pulser == 0:
                return answer

            elif self.awg_pulses_pulser == 1:
                # join AWG and MW pulses in order to add AMP_ON and LNA_PROTECT for them together
                for index, element in enumerate(answer):
                    # memorize indexes
                    if element[0, 0] == self.channel_dict_pulser['MW']:
                        mw_index = index
                    elif element[0, 0] == self.channel_dict_pulser['AWG']:
                        awg_index = index

                # combines arrays of MW and AWG pulses if there is MW and AWG pulses
                try:
                    # continuation of combining
                    answer[mw_index] = np.concatenate((answer[mw_index], answer[awg_index]), axis = 0)
                    # delete duplicated AWG pulses; answer is python list -> pop
                    answer.pop(awg_index)

                except UnboundLocalError:
                    pass


                #new_ans = self.process_and_merge_rect_awg(answer, target_channel=128, gap_threshold=75)
                return answer

        elif self.test_flag == 'test':
            # according to 0 element (channel number)
            answer = np.split(np_array, np.where(np.diff(np_array[:,0]))[0] + 1)

            if self.awg_pulses_pulser == 0:
                return answer

            elif self.awg_pulses_pulser == 1:
                # attempt to join AWG and MW pulses in order to add AMP_ON and LNA_PROTECT for them together
                for index, element in enumerate(answer):
                    # memorize indexes
                    if element[0, 0] == self.channel_dict_pulser['MW']:
                        mw_index = index
                    elif element[0, 0] == self.channel_dict_pulser['AWG']:
                        awg_index = index

                # combines arrays if there is MW and AWG pulses
                try:
                    answer[mw_index] = np.concatenate((answer[mw_index], answer[awg_index]), axis = 0)
                    # delete duplicated AWG pulses; answer is python list -> pop
                    answer.pop(awg_index)

                except UnboundLocalError:
                    pass

                #new_ans = self.process_and_merge_rect_awg(answer, target_channel=128, gap_threshold=75)

                return answer

    def process_and_merge_rect_awg(self, data_list, target_channel=128, gap_threshold=70):
        if data_list is None or len(data_list) == 0:
            return []
        
        all_data = np.array(data_list)
        
        target_mask = all_data[:, 0] == target_channel
        target_rows = all_data[target_mask]
        other_rows = all_data[~target_mask]
        
        if len(target_rows) == 0:
            #return np.split(all_data, np.where(np.diff(all_data[:, 0]))[0] + 1)
            return all_data[all_data[:, 0].argsort()]

        target_rows = target_rows[target_rows[:, 1].argsort()]
        
        merged_target = []
        current = target_rows[0].copy()
        
        for i in range(1, len(target_rows)):
            next_row = target_rows[i]
            
            gap = next_row[1] - current[2]
            
            if gap < gap_threshold:
                current[2] = max(current[2], next_row[2])
            else:
                merged_target.append(current.copy())
                current = next_row.copy()
        
        merged_target.append(current.copy())
        merged_target_arr = np.array(merged_target)

        if len(other_rows) == 0:
            final_result = merged_target_arr
        else:
            final_result = np.vstack([other_rows, merged_target_arr])

        final_result = final_result[final_result[:, 0].argsort()]
        #sort
        #final_result = final_result[np.lexsort((final_result[:, 1], final_result[:, 0]))]
        
        #diff_indices = np.where(np.diff(final_result[:, 0].astype(float)))[0] + 1
        #res_list = np.split(final_result, diff_indices)

        return final_result

    def add_synt2_pulses_pulser(self, pulses):
        """
        SYNT2 windows for the pulses listed in pulser_default_synt(2, ...): rows on
        the SYNT2 channel covering each RECT_AWG gate from synt2_lead before to
        synt2_trail after. pulser_update() inverts the SYNT2 bit over the sequence,
        so the line is on everywhere except these windows. Rebuilt on every update,
        so the windows follow shifts, increments, resets and live edits
        """
        if self.synt_number != 2 or len(self.synt2_pulses_pulser) == 0:
            return pulses
        awg_pairs = { p['name']: p for p in self.pulse_array_pulser if p['channel'] == 'AWG' }
        triggers = { p['name'] for p in self.pulse_array_pulser if p['channel'] == 'TRIGGER_AWG' }
        windows = []
        for name in self.synt2_pulses_pulser:
            if self.test_flag == 'test':
                assert(name in triggers), f'SYNT2 pulse {name} is not a TRIGGER_AWG pulse'
            if name + 'AWG' in awg_pairs:
                gate = self.convertion_to_numpy_pulser( [awg_pairs[name + 'AWG']] )[0]
                windows.append( [2**self.channel_dict_pulser['SYNT2'], gate[1] - self.synt2_lead_pulser, gate[2] + self.synt2_trail_pulser] )
        if len(windows) == 0:
            return pulses
        if self.test_flag == 'test':
            selected = { n + 'AWG' for n in self.synt2_pulses_pulser }
            for pair_name, pair in awg_pairs.items():
                if pair_name in selected:
                    continue
                gate = self.convertion_to_numpy_pulser( [pair] )[0]
                for w in windows:
                    assert(gate[2] <= w[1] or gate[1] >= w[2]), f'SYNT2 window overlaps the SYNT1 AWG pulse {pair_name[:-3]}'
        return np.vstack( (pulses, np.asarray(windows, dtype = np.int64)) ).astype(np.int64)

    def extending_rect_awg_pulser(self, np_array):
        """
        Replace RECT_AWG pulse with the extending one (in the same way as AMP_ON and LNA_PROTECT)
        
        Instead of directly changing self.pulse_array_pulser we change the output of 
        self.splitting_acc_to_channel_pulser() and use this function in the output of preparing_to_bit_pulse_pulser()


        """
        if self.test_flag != 'test':
            answer = self.splitting_acc_to_channel_pulser( self.convertion_to_numpy_pulser( np_array ) )
            # return flatten np.array of pulses that has the same format as self.convertion_to_numpy_pulser( np_array )
            # but with extended RECT_AWG pulse
            for index, element in enumerate(answer):
                if element[0, 0] == 2**self.channel_dict_pulser['MW'] or element[0, 0] == 2**self.channel_dict_pulser['AWG']:
                    answer[index] = self.check_problem_pulses_pulser(element)
            
            return np.asarray(list(chain(*answer)))

        elif self.test_flag == 'test':
            answer = self.splitting_acc_to_channel_pulser( self.convertion_to_numpy_pulser( np_array ) )
            # iterate over all pulses at different channels
            for index, element in enumerate(answer):
                if element[0, 0] == 2**self.channel_dict_pulser['MW'] or element[0, 0] == 2**self.channel_dict_pulser['AWG'] or element[0, 0] == 2**self.channel_dict_pulser['TRIGGER_AWG']:
                    answer[index] = self.check_problem_pulses_pulser(element)
                        
            return np.asarray(list(chain(*answer)))

    def check_problem_pulses_pulser(self, np_array):
        """
        A function for checking whether there is a two
        close to each other pulses (less than 40 ns)
        In auto_defense_pulser = True we checked everything except
        AMN_ON and LNA_PROTECT
        """
        if self.test_flag != 'test':
            # sorted pulse list in order to be able to have an arbitrary pulse order inside
            # the definition in the experimental script
            sorted_np_array = np.asarray(sorted(np_array, key = lambda x: int(x[1])), dtype = np.int64)

            ### compare the end time with the start time for each couple of pulses
            index = 0
            data_to_check = sorted_np_array[:-1] 

            while index < len(sorted_np_array) - 1:
                element = sorted_np_array[index]
                next_element = sorted_np_array[index + 1]

                if next_element[1] - element[2] < self.min_pulse_length_pulser:

                    #sorted_np_array[index][2] = next_element[2]
                    sorted_np_array[index][2] = max(element[2], next_element[2])
                    sorted_np_array = np.delete(sorted_np_array, index + 1, 0)

                    if self.mes == 0:
                        general.message_test(f'Overlapping pulses or two pulses with less than {self.min_pulse_length_pulser} ns distance')
                        self.mes = 1
                    
                    index = 0
                    continue
                        
                index += 1

            return sorted_np_array

        elif self.test_flag == 'test':
            sorted_np_array = np.asarray(sorted(np_array, key = lambda x: int(x[1])), dtype = np.int64)
            index = 0
            data_to_check = sorted_np_array[:-1] 

            while index < len(sorted_np_array) - 1:
                element = sorted_np_array[index]
                next_element = sorted_np_array[index + 1]

                if next_element[1] - element[2] < self.min_pulse_length_pulser:
                    ####if element[0] == 2**self.channel_dict_pulser['TRIGGER_AWG']:
                    ####    assert False, 'Overlapping AWG pulses'
                    ####else:

                        #sorted_np_array[index][2] = next_element[2]
                        sorted_np_array[index][2] = max(element[2], next_element[2])
                        sorted_np_array = np.delete(sorted_np_array, index + 1, 0)

                        if self.mes == 0:
                            if element[0] == 2**self.channel_dict_pulser['TRIGGER_AWG']:
                                general.message_test(f'Overlapping AWG pulses')
                            else:
                                #general.message_test(f'Overlapping pulses or two pulses with less than {self.min_pulse_length_pulser} ns distance')
                                pass
                            self.mes = 1
                        
                        index = 0 
                        continue
                        
                index += 1

            return sorted_np_array

    def check_problem_pulses_phase_pulser(self, np_array):
        """
        A function for checking whether there is a two
        close to each other pulses (less than 12 ns)
        In auto_defense_pulser = True by this function we checked only 
        -X +Y -Y pulses since they have different minimal distance
        """
        if self.test_flag != 'test':
            # sorted pulse list in order to be able to have an arbitrary pulse order inside
            # the definition in the experimental script
            sorted_np_array = np.asarray(sorted(np_array, key = lambda x: int(x[1])), dtype = np.int64)

            ## 16-09-2021; An attempt to optimize the speed; all pulses should be already checked in the TEST RUN
            ## Uncomment everything starting with ## if needed

            ### compare the end time with the start time for each couple of pulses
            ##for index, element in enumerate(sorted_np_array[:-1]):
            ##    if sorted_np_array[index + 1][1] - element[2] < self.minimal_distance_phase_pulser:
            ##        assert(1 == 2), 'Overlapping pulses or two pulses with less than ' + str(self.minimal_distance_phase_pulser * self.timebase_pulser) + ' ns distance'
            ##    else:
            ##        pass

            return sorted_np_array

        elif self.test_flag == 'test':
            sorted_np_array = np.asarray(sorted(np_array, key = lambda x: int(x[1])), dtype = np.int64)

            # compare the end time with the start time for each couple of pulses
            for index, element in enumerate(sorted_np_array[:-1]):
                if sorted_np_array[index + 1][1] - element[2] < self.minimal_distance_phase_pulser:
                    assert(1 == 2), f'Overlapping pulses or two pulses with less than {self.minimal_distance_phase_pulser * self.timebase_pulser} ns distance'
                else:
                    pass

            return np_array

    def delete_duplicates_pulser(self, np_array):
        """
        Auxilary function that delete duplicates from numpy array
        It is used when we deal with AMP_ON and LNA_PROTECT pulses
        with less than 12 ns distance
        """
        rows = np.asarray(np_array)
        if len(rows) == 0:
            return np.unique(rows, axis = 0)
        # np.unique(..., axis = 0) sorts rows lexicographically; for the
        # small arrays used here a Python set + sort is much faster and
        # gives the identical result
        return np.asarray(sorted(set(map(tuple, rows.tolist()))), dtype = np.int64)

    def preparing_to_bit_pulse_pulser(self, np_array):
        """
        For pulses at each channel we check whether there is overlapping pulses using 
        check_problem_pulses_pulser()

        This function also automatically adds LNA_PROTECT and AMP_ON pulses 
        using add_amp_on_pulses() / add_lna_protect_pulses_pulser() and check
        them on the distance < 12 ns, if so they are combined in one pulse inside 
        instruction_pulse_short_lna_amp_pulser() function

        for phase pulses the minimal distance for checking is 10 ns
        for mw, awg or cross mw-awg - 40 ns

        RECT_AWG pulses are shifted back in order to compare their distance with MW pulses

        """
        if self.test_flag != 'test':
            if self.auto_defense_pulser == 'False':
                split_pulse_array = self.splitting_acc_to_channel_pulser( self.convertion_to_numpy_pulser( np_array ) )
                # iterate over all pulses at different channels
                for index, element in enumerate(split_pulse_array):
                    # for all pulses just check 40 ns distance
                    self.check_problem_pulses_pulser(element)
                    # get assertion error if the distance < 40 ns
                    
                return self.convertion_to_numpy_pulser( np_array )

            elif self.auto_defense_pulser == 'True':
                # for delete AWG pulses before overlap check; and for checking only AWG pulses
                awg_index = []
                mw_index = []
                # for checking of overlap MW and non-shifted AWG; in the real pulse sequence AWG is converted to shifter RECT_AWG
                shifted_back_awg_pulses = []

                split_pulse_array = self.splitting_acc_to_channel_pulser( self.convertion_to_numpy_pulser( np_array ) )

                # iterate over all pulses at different channels
                for index, element in enumerate(split_pulse_array):
                    if element[0, 0] == 2**self.channel_dict_pulser['MW'] or element[0, 0] == 2**self.channel_dict_pulser['AWG']:

                        self.check_problem_pulses_pulser(element)
                        
                        #if self.awg_pulses_pulser != 1:
                        #    # for MW pulses check 40 ns distance and add AMP_ON, LNA_PROTECT pulses
                        #    self.check_problem_pulses_pulser(element)
                        #else:
                        #    # for AWG we do not check 40 ns distance, since RECT_AWG will be extended in the same way as AMP_ON
                        #    for index_awg_mw, element_awg_mw in enumerate(element):
                        #        if element_awg_mw[0] == self.channel_dict_pulser['AWG']:
                        #            # shift back RECT_AWG to AWG
                        #            shifted_back_awg_pulses.append([element_awg_mw[0], element_awg_mw[1] + 0*int(self.rect_awg_switch_delay_pulser/self.timebase_pulser), \
                        #                element_awg_mw[2] + 0*int(self.rect_awg_switch_delay_pulser/self.timebase_pulser) - 0*int(self.rect_awg_switch_delay_pulser/self.timebase_pulser) - 0*int(self.rect_awg_delay_pulser/self.timebase_pulser)])
                        #
                        #            awg_index.append(index_awg_mw)
                        #
                        #        elif element_awg_mw[0] == self.channel_dict_pulser['MW']:
                        #            mw_index.append(index_awg_mw)
                        #
                        #
                        #    no_mw_element = np.delete( element, list(dict.fromkeys(mw_index)), axis = 0 ).tolist()
                        #    no_awg_element = np.delete( element, list(dict.fromkeys(awg_index)), axis = 0 ).tolist()
                        #    # if there is no MW
                        #    try:
                        #        shifted_back_awg_mw = np.concatenate((no_awg_element, shifted_back_awg_pulses), axis = 0)
                        #    except ValueError:
                        #        shifted_back_awg_mw = shifted_back_awg_pulses
                        #    
                        #    self.check_problem_pulses_pulser(no_awg_element)
                        #    self.check_problem_pulses_pulser(no_mw_element)
                        #    self.check_problem_pulses_pulser(shifted_back_awg_mw)

                        # add AMP_ON and LNA_PROTECT
                        amp_on_pulses = self.add_amp_on_pulses_pulser(element)
                        lna_pulses = self.add_lna_protect_pulses_pulser(element)

                        # check AMP_ON, LNA_PROTECT pulses on < 12 ns distance
                        cor_pulses_amp, prob_pulses_amp = self.check_problem_pulses_amp_lna_pulser(amp_on_pulses)
                        cor_pulses_lna, prob_pulses_lna = self.check_problem_pulses_amp_lna_pulser(lna_pulses)

                        # combining short distance AMP_ON pulses; the action depends on
                        # whether there are "problenatic pulses" (prob_pulses_amp)
                        # cor_pulses_amp - pulses with > 12 ns distance
                        # problenatic pulses are joined by convertion to bit array, applying 
                        # check_short_pulses_pulser() / joining_pulses_pulser() inside convert_to_bit_pulse_amp_lna_pulser()
                        # and back to instruction instruction_pulse_short_lna_amp_pulser()
                        if prob_pulses_amp[0][0] == 0:
                            cor_pulses_amp_final = cor_pulses_amp
                        elif cor_pulses_amp[0][0] == 0:
                            # nothing to concatenate
                            amp_on_pulses = self.convert_to_bit_pulse_amp_lna_pulser(prob_pulses_amp, self.channel_dict_pulser['AMP_ON'])
                            cor_pulses_amp_final = amp_on_pulses
                        else:
                            amp_on_pulses = self.convert_to_bit_pulse_amp_lna_pulser(prob_pulses_amp, self.channel_dict_pulser['AMP_ON'])
                            try:
                                #cor_pulses_amp_final = cor_pulses_amp, self.instruction_pulse_short_lna_amp_pulser(amp_on_pulses)
                                cor_pulses_amp_final = np.concatenate((cor_pulses_amp, amp_on_pulses), axis = 0)
                            except ValueError:
                                cor_pulses_amp_final = np.concatenate((cor_pulses_amp, amp_on_pulses), axis = 0)

                        # combining short distance LNA_PROTECT pulses
                        if prob_pulses_lna[0][0] == 0:
                            cor_pulses_lna_final = cor_pulses_lna
                        elif cor_pulses_lna[0][0] == 0:
                            # nothing to concatenate
                            lna_pulses = self.convert_to_bit_pulse_amp_lna_pulser(prob_pulses_lna, self.channel_dict_pulser['LNA_PROTECT'])
                            cor_pulses_lna_final = lna_pulses
                        else:
                            lna_pulses = self.convert_to_bit_pulse_amp_lna_pulser(prob_pulses_lna, self.channel_dict_pulser['LNA_PROTECT'])
                            cor_pulses_lna_final =  np.concatenate((cor_pulses_lna, lna_pulses), axis = 0)


                    elif element[0, 0] == 2**self.channel_dict_pulser['-X'] or element[0, 0] == 2**self.channel_dict_pulser['+Y']:
                        pass
                        # for phase pulses just check 10 ns distance
                        # self.check_problem_pulses_pulser(element)
                        # get assertion error if the distance < 10 ns
                    else:
                        pass
                        # for non-MW pulses just check 40 ns distance
                        #self.check_problem_pulses_pulser(element)
                        # get assertion error if the distance < 40 ns

                # combine all pulses
                # split_pulse_array already contains the extended RECT_AWG
                # pulses; sorting the MW / AWG groups and flattening it is
                # equivalent to self.extending_rect_awg_pulser( self.pulse_array_pulser )
                # but avoids re-parsing the whole pulse array
                extended = [ self.check_problem_pulses_pulser(element) \
                    if ( element[0, 0] == 2**self.channel_dict_pulser['MW'] or element[0, 0] == 2**self.channel_dict_pulser['AWG'] ) \
                    else element for element in split_pulse_array ]
                try:
                    raw = np.vstack( (np.asarray(list(chain(*extended))), cor_pulses_amp_final, cor_pulses_lna_final))
                    answer = self.process_and_merge_rect_awg(raw, target_channel=128, gap_threshold=75)
                    return answer

                # when we do not MW pulses at all
                except UnboundLocalError:
                    return np.asarray(list(chain(*extended)))

        elif self.test_flag == 'test':
            if self.auto_defense_pulser == 'False':
                split_pulse_array = self.splitting_acc_to_channel_pulser( self.convertion_to_numpy_pulser( np_array ) )

                # iterate over all pulses at different channels
                for index, element in enumerate(split_pulse_array):
                    # for all pulses just check 40 ns distance
                    self.check_problem_pulses_pulser(element)
                    # get assertion error if the distance < 40 ns
                    
                return self.convertion_to_numpy_pulser( np_array )

            elif self.auto_defense_pulser == 'True':
                awg_index = []
                mw_index = []
                shifted_back_awg_pulses = []

                split_pulse_array = self.splitting_acc_to_channel_pulser( self.convertion_to_numpy_pulser( np_array ) )
                
                for index, element in enumerate(split_pulse_array):
                    if element[0, 0] == 2**self.channel_dict_pulser['MW'] or element[0, 0] == 2**self.channel_dict_pulser['AWG']:

                        self.check_problem_pulses_pulser(element)

                        #if self.awg_pulses_pulser != 1:
                        #    # for MW pulses check 40 ns distance and add AMP_ON, LNA_PROTECT pulses
                        #    self.check_problem_pulses_pulser(element)
                        #else:
                        #    # for AWG we do not check 40 ns distance, since RECT_AWG will be extended in the same way as AMP_ON
                        #   for index_awg_mw, element_awg_mw in enumerate(element):
                        #        if element_awg_mw[0] == self.channel_dict_pulser['AWG']:
                        #            # shift back RECT_AWG to AWG
                        #            shifted_back_awg_pulses.append([element_awg_mw[0], element_awg_mw[1] + 0*int(self.rect_awg_switch_delay_pulser/self.timebase_pulser), \
                        #                element_awg_mw[2] + 0*int(self.rect_awg_switch_delay_pulser/self.timebase_pulser) - 0*int(self.rect_awg_switch_delay_pulser/self.timebase_pulser) - 0*int(self.rect_awg_delay_pulser/self.timebase_pulser)])
                        #
                        #            awg_index.append(index_awg_mw)
                        #
                        #        elif element_awg_mw[0] == self.channel_dict_pulser['MW']:
                        #            mw_index.append(index_awg_mw)
                        #
                        #
                        #    no_mw_element = np.delete( element, list(dict.fromkeys(mw_index)), axis = 0 ).tolist()
                        #    no_awg_element = np.delete( element, list(dict.fromkeys(awg_index)), axis = 0 ).tolist()
                        #    # if there is no MW
                        #    try:
                        #        shifted_back_awg_mw = np.concatenate((no_awg_element, shifted_back_awg_pulses), axis = 0)
                        #    except ValueError:
                        #        shifted_back_awg_mw = shifted_back_awg_pulses
                        #    
                        #    self.check_problem_pulses_pulser(no_awg_element)
                        #    # 09-10-2021 Commented next line for full AWG ESEEM
                        #    # uncomment in case of problems
                        #    self.check_problem_pulses_pulser(no_mw_element)
                        #    self.check_problem_pulses_pulser(shifted_back_awg_mw)

                            ##with open("test.out", "a") as f:
                            ##    np.savetxt(f, no_mw_element, delimiter=',', fmt = '%u') 
                            
                            ##f.close()

                        amp_on_pulses = self.add_amp_on_pulses_pulser(element)
                        lna_pulses = self.add_lna_protect_pulses_pulser(element)

                        # check AMP_ON, LNA_PROTECT pulses
                        cor_pulses_amp, prob_pulses_amp = self.check_problem_pulses_amp_lna_pulser(amp_on_pulses)
                        cor_pulses_lna, prob_pulses_lna = self.check_problem_pulses_amp_lna_pulser(lna_pulses)


                        # combining short distance AMP_ON pulses
                        if prob_pulses_amp[0][0] == 0:
                            cor_pulses_amp_final = cor_pulses_amp
                        elif cor_pulses_amp[0][0] == 0:
                            # nothing to concatenate
                            amp_on_pulses = self.convert_to_bit_pulse_amp_lna_pulser(prob_pulses_amp, self.channel_dict_pulser['AMP_ON'])
                            cor_pulses_amp_final = amp_on_pulses
                        else:
                            amp_on_pulses = self.convert_to_bit_pulse_amp_lna_pulser(prob_pulses_amp, self.channel_dict_pulser['AMP_ON'])
                            try:
                                cor_pulses_amp_final = np.concatenate((cor_pulses_amp, amp_on_pulses), axis = 0)
                            except ValueError:
                                #self.instruction_pulse_short_lna_amp_pulser(amp_on_pulses)
                                cor_pulses_amp_final = np.concatenate((cor_pulses_amp, amp_on_pulses), axis = 0)


                        # combining short distance LNA_PROTECT pulses
                        if prob_pulses_lna[0][0] == 0:
                            cor_pulses_lna_final = cor_pulses_lna
                        elif cor_pulses_lna[0][0] == 0:
                            # nothing to concatenate
                            lna_pulses = self.convert_to_bit_pulse_amp_lna_pulser(prob_pulses_lna, self.channel_dict_pulser['LNA_PROTECT'])
                            cor_pulses_lna_final =  lna_pulses

                        else:
                            lna_pulses = self.convert_to_bit_pulse_amp_lna_pulser(prob_pulses_lna, self.channel_dict_pulser['LNA_PROTECT'])
                            cor_pulses_lna_final =  np.concatenate((cor_pulses_lna, lna_pulses), axis = 0)



                    elif element[0, 0] == 2**self.channel_dict_pulser['-X'] or element[0, 0] == 2**self.channel_dict_pulser['+Y']:
                        # for phases pulses just check 10 ns distance
                        self.check_problem_pulses_phase_pulser(element)
                    else:
                        # for non-MW pulses just check 40 ns distance
                        self.check_problem_pulses_pulser(element)

                # combine all pulses
                # split_pulse_array already contains the extended RECT_AWG
                # pulses; sorting the MW / AWG / TRIGGER_AWG groups and
                # flattening it is equivalent to
                # self.extending_rect_awg_pulser( self.pulse_array_pulser )
                extended = [ self.check_problem_pulses_pulser(element) \
                    if ( element[0, 0] == 2**self.channel_dict_pulser['MW'] or element[0, 0] == 2**self.channel_dict_pulser['AWG'] \
                         or element[0, 0] == 2**self.channel_dict_pulser['TRIGGER_AWG'] ) \
                    else element for element in split_pulse_array ]
                try:
                    raw = np.vstack( (np.asarray(list(chain(*extended))), cor_pulses_amp_final, cor_pulses_lna_final))
                    answer = self.process_and_merge_rect_awg(raw, target_channel=128, gap_threshold=75)
                    return answer

                except UnboundLocalError:
                    return np.asarray(list(chain(*extended)))

    def split_into_parts_pulser(self, np_array, rep_time):
        """
        This function is adapted for using with Micran pulse generator instructions
        """
        if self.test_flag != 'test':
            answer = []
            min_list = []
            pulses = self.preparing_to_bit_pulse_pulser(np_array)
            pulses = self.add_synt2_pulses_pulser(pulses)

            sorted_pulses_start = np.asarray(sorted(pulses, key = lambda x: int(x[1])), dtype = np.int64)

            #LASER HERE
            # [[256 125 145] [  2 160 188] [  4 160 238] [  8 245 253] [  2 260 296] [  4 260 361] [ 16 330 361] [  8 345 361] [  1 455 505]]


            # self.max_pulse_length_pulser is 2000 ns now
            index_jump = self.split_points_pulser(sorted_pulses_start)
            sorted_arrays_parts = np.split(sorted_pulses_start, index_jump + 1)

            for index, element in enumerate(sorted_arrays_parts):
                instructions, min_value = self.instructions_from_part_pulser(element)

                answer.append(instructions)
                # keep them all for further shifting
                min_list.append(min_value)
            # at this point we have different array for different interval:
            # I. E. [[[0, 0, 70], [6, 70, 200], [14, 270, 20], [4, 290, 100],\
            # [0, 390, 560], [1, 950, 20]], [[0, 0, 20000050], [6, 20000050, 200], [14, 20000250, 30], [4, 20000280, 100]]]

            # We should adjust the beginning of all sub array with index >= 1
            for index, element in enumerate(answer):
                # the first sub array is ok
                if index == 0:
                    pass
                elif index > 0:
                    # the second and further should be shifted using data from the previous sub array
                    shift_region = answer[index - 1][-1][1] + answer[index - 1][-1][2]
                    # sweep through sub array
                    for index2, element2 in enumerate(element):
                        # to take into account the jump region between two sub arrays
                        # - min_list[0]*self.timebase_pulser common shifting of the first pulse
                        if index2 == 0:
                            element2[1] = shift_region
                            element2[2] = min_list[index]*1 + element2[2] - shift_region - min_list[0]*1
                        elif index2 > 0:
                            element2[1] = element2[1] + min_list[index]*1 - min_list[0]*1
                            #element2[2] = min_list[index]*1 + element2[2] - shift_region - min_list[0]*1

                    #shift_region = element[-1][1] + element[-1][2]
                    #general.message(shift_region)

                        #general.message(element)
                        #element[0][1] = answer[index - 1][-1][1] + answer[index - 1][-1][2]
                        #element[0][2] = element[0][2] - element[0][1]

            # flatten list
            one_array = sum(answer, [])
            # append delay for repetition rate
            #one_array.append( [0, one_array[-1][1] + one_array[-1][2], \
            #    rep_time - one_array[-1][2] - one_array[-1][1]] )

            if int( rep_time / self.timebase_pulser ) - one_array[-1][2] - one_array[-1][1] > (self.min_pulse_length_pulser + 4):
                one_array.append( [0, one_array[-1][1] + one_array[-1][2], \
                    int( rep_time / self.timebase_pulser ) - one_array[-1][2] - one_array[-1][1]] )

                return one_array
            else:
                general.message('Pulse sequence is longer than one period of the repetition rate')
                sys.exit()

        elif self.test_flag == 'test':
            answer = []
            min_list = []

            pulses = self.preparing_to_bit_pulse_pulser(np_array)
            pulses = self.add_synt2_pulses_pulser(pulses)

            sorted_pulses_start = np.asarray(sorted(pulses, key = lambda x: int(x[1])), dtype = np.int64)
            # self.max_pulse_length_pulser is 2000 ns now
            index_jump = self.split_points_pulser(sorted_pulses_start)
            sorted_arrays_parts = np.split(sorted_pulses_start, index_jump + 1)

            for index, element in enumerate(sorted_arrays_parts):
                instructions, min_value = self.instructions_from_part_pulser(element)

                answer.append(instructions)
                # keep them all for further shifting
                min_list.append(min_value)

            # We should adjust the beginning of all sub array with index >= 1
            for index, element in enumerate(answer):
                # the first sub array is ok
                if index == 0:
                    pass
                elif index > 0:
                    # the second and further should be shifted using data from the previous sub array
                    shift_region = answer[index - 1][-1][1] + answer[index - 1][-1][2]
                    # sweep through sub array
                    for index2, element2 in enumerate(element):
                        # to take into account the jump region between two sub arrays
                        if index2 == 0:
                            element2[1] = shift_region
                            element2[2] = min_list[index]*1+ element2[2] - shift_region - min_list[0]*1
                        elif index2 > 0:
                            element2[1] = element2[1] + min_list[index]*1 - min_list[0]*1
                        
                    #shift_region = element[-1][1] + element[-1][2]
                    #general.message(shift_region)

                        #general.message(element)
                        #element[0][1] = answer[index - 1][-1][1] + answer[index - 1][-1][2]
                        #element[0][2] = element[0][2] - element[0][1]

            one_array = sum(answer, [])

            if int( rep_time / self.timebase_pulser ) - one_array[-1][2] - one_array[-1][1] > (self.min_pulse_length_pulser + 4):
                one_array.append( [0, one_array[-1][1] + one_array[-1][2], \
                    int( rep_time / self.timebase_pulser ) - one_array[-1][2] - one_array[-1][1]] )
                return one_array
            else:
                assert(1 == 2), 'Pulse sequence is longer than one period of the repetition rate'             

    def split_points_pulser(self, sorted_pulses):
        """
        Indices after which a start-sorted pulse array can be cut into parts:
        the gap to the next start exceeds max_pulse_length_pulser and every
        earlier pulse (including long LASER / DETECTION pulses) has already ended
        """
        starts = sorted_pulses[:, 1]
        ends_so_far = np.maximum.accumulate(sorted_pulses[:, 2])
        long_gap = np.diff(starts, axis = 0) > int(self.max_pulse_length_pulser / self.timebase_pulser)
        return np.where( long_gap & (starts[1:] > ends_so_far[:-1]) )[0]

    def instructions_from_part_pulser(self, np_array):
        """
        Event-based replacement for the convert_to_bit_pulse_pulser() +
        leading-zero prepend + instruction_pulse_pulser() sequence used in
        split_into_parts_pulser(), producing exactly the same instruction
        list without materializing the per-clock-tick bit array.

        The output word in every time interval is the bitwise OR of the
        channel bits of all pulses covering that interval; instructions
        are the maximal intervals of constant output word, including
        zero-word gaps. As in the original code one extra zero tick is
        prepended in front of the part.
        Returns (final_pulse_array, min_pulse) where final_pulse_array is
        a list of [output_word, start, length] instructions in clock
        ticks and min_pulse is the start of the part in clock ticks
        """
        part = np_array if isinstance(np_array, list) else np_array.tolist()
        starts = [p[1] for p in part]
        ends = [p[2] for p in part]
        max_pulse = max(ends)
        min_pulse = min(starts) - self.add_shift_pulser

        # boundaries of the intervals on which the output word is constant;
        # (min_pulse - 1) accounts for the prepended zero tick and the last
        # boundary is always max_pulse (the largest pulse end)
        boundaries = [min_pulse - 1] + sorted(set(starts).union(ends, (min_pulse,)))

        # output word on [boundaries[k], boundaries[k+1]): bitwise OR of
        # channel bits of all pulses covering the left edge
        words = []
        for k in range(len(boundaries) - 1):
            left_edge = boundaries[k]
            word = 0
            for p in part:
                if p[1] <= left_edge < p[2]:
                    word |= p[0]
            words.append(word)

        # merge adjacent intervals with equal output word and convert
        # to [output_word, start, length] instructions
        final_pulse_array = []
        seg_start = boundaries[0]
        prev_word = words[0]
        for k in range(1, len(words)):
            if words[k] != prev_word:
                final_pulse_array.append( [prev_word, seg_start - boundaries[0], boundaries[k] - seg_start] )
                seg_start = boundaries[k]
                prev_word = words[k]
        final_pulse_array.append( [prev_word, seg_start - boundaries[0], max_pulse - seg_start] )

        return final_pulse_array, min_pulse

    def convert_to_bit_pulse_pulser(self, np_array):
        """
        A function to calculate in which time interval
        two or more different channels are on.
        All the pulses converted in an bit_array of 0 and 1, where
        1 corresponds to the time interval when the channel is on.
        The size of the bit_array is determined by the total length
        of the full pulse sequence.
        Finally, a bit_array is multiplied by a ch in order to
        calculate CH instructions.

        It is optimized for using at subarrays inside split_into_parts_pulser()
        """

        if self.test_flag != 'test':

            pulses = np_array

            max_pulse = pulses[:, 2].max()
            min_pulse = pulses[:, 1].min() - self.add_shift_pulser
            
            bit_array = np.zeros(max_pulse - min_pulse, dtype=np.int64)
            
            for bit_val, start, end in pulses:
                s = start - min_pulse
                e = end - min_pulse
                bit_array[s:e] |= bit_val
            
            return bit_array, min_pulse

            """
            #pulses = self.preparing_to_bit_pulse_pulser(np_array)
            pulses = np_array
            max_pulse = np.amax(pulses[:,2])
            # we get rid of constant shift in the first pulse, since
            # it is useless in terms of pulse bluster instructions
            # the first pulse in sequence will start at 50 ns all other shifted accordingly
            # this value can be adjust by add_shift_pulser parameter (multiplited by self.timebase_pulser)
            min_pulse = np.amin(pulses[:,1]) - self.add_shift_pulser

            bit_array = np.zeros( max_pulse - min_pulse, dtype = np.int64 )

            i = 0
            while i < len(pulses):
                # convert each pulse in an array of 0 and 1,
                # 1 corresponds to the time interval, where the channel is on
                translation_array = pulses[i, 0]*np.concatenate( (np.zeros( pulses[i, 1] - min_pulse, dtype = np.int64), \
                        np.ones(pulses[i, 2] - pulses[i, 1], dtype = np.int64), \
                        np.zeros(max_pulse - pulses[i, 2], dtype = np.int64)), axis = None)
                
                # summing arrays for each pulse into the finalbit_array
                bit_array = bit_array + translation_array

                # ITC bridge with two syntetizer
                # AWG channel uses synt2 as default
                # we need to add a pulse
                # RECT/AWG pulse: pulses[i, 0] == 2**7
                #if self.synt_number == 1 and pulses[i, 0] == 2**7:
                #    bit_array = bit_array + 2**self.channel_dict_pulser[self.ch9]*np.concatenate( (np.zeros( pulses[i, 1] - min_pulse + self.synt2_shift, dtype = np.int64), \
                #        np.ones(pulses[i, 2] - pulses[i, 1] + self.synt2_ext, dtype = np.int64), \
                #        np.zeros(max_pulse - pulses[i, 2] - self.synt2_shift - self.synt2_ext, dtype = np.int64)), axis = None)

                i += 1

            return bit_array, min_pulse
            """

        elif self.test_flag == 'test':

            pulses = np_array

            max_pulse = pulses[:, 2].max()
            min_pulse = pulses[:, 1].min() - self.add_shift_pulser
            
            bit_array = np.zeros(max_pulse - min_pulse, dtype=np.int64)
            
            for bit_val, start, end in pulses:
                s = start - min_pulse
                e = end - min_pulse
                bit_array[s:e] |= bit_val
            
            return bit_array, min_pulse


            """
            #pulses = self.preparing_to_bit_pulse_pulser(np_array)
            pulses = np_array

            max_pulse = np.amax(pulses[:,2])
            min_pulse = np.amin(pulses[:,1]) - self.add_shift_pulser

            bit_array = np.zeros( max_pulse - min_pulse, dtype = np.int64 )
            
            i = 0
            while i < len(pulses):
                # convert each pulse in an array of 0 and 1,
                # 1 corresponds to the time interval, where the channel is on
                translation_array = pulses[i, 0]*np.concatenate( (np.zeros( pulses[i, 1] - min_pulse, dtype = np.int64), \
                        np.ones(pulses[i, 2] - pulses[i, 1], dtype = np.int64), \
                        np.zeros(max_pulse - pulses[i, 2], dtype = np.int64)), axis = None)
                
                # summing arrays for each pulse into the finalbit_array
                bit_array = bit_array + translation_array

                # ITC bridge with two syntetizer
                # AWG channel uses synt2 as default
                # we need to add a pulse
                # RECT/AWG pulse: pulses[i, 0] == 2**7
                #if self.synt_number == 1 and pulses[i, 0] == 2**7:
                #    bit_array = bit_array + 2**self.channel_dict_pulser[self.ch9]*np.concatenate( (np.zeros( pulses[i, 1] - min_pulse + self.synt2_shift, dtype = np.int64), \
                #        np.ones(pulses[i, 2] - pulses[i, 1] + self.synt2_ext, dtype = np.int64), \
                #        np.zeros(max_pulse - pulses[i, 2] - self.synt2_shift - self.synt2_ext, dtype = np.int64)), axis = None)

                i += 1

            return bit_array, min_pulse
            """

    def convert_to_bit_pulse_visualizer_pulser(self, np_array):
        """
        The same function optimized for using in pulser_visualize()
        in which we DO NOT split all area into subarrays if 
        there are > 2000 ns distance between pulses
        
        A constant shift in the first pulse is omitted

        Note that this function provides a different treatment of
        pulse sequence. It order to check what EXACTLY we havw after
        convert_to_bit_pulse_pulser() use convert_to_bit_pulse_visualizer_final_instructions()
        """

        if self.test_flag != 'test':
            pulses = self.preparing_to_bit_pulse_pulser(np_array)
            #pulses = np_array
            #for index, element in enumerate(pulses):
            #    element[2] = element[1] + element[2]  
            max_pulse = np.amax(pulses[:,2])
            min_pulse = np.amin(pulses[:,1])

            #bit_array = np.zeros( 2*(max_pulse - min_pulse), dtype = np.int64 )
            bit_array_pulses = []

            i = 0
            while i < len(pulses):
                # convert each pulse in an array of 0 and 1,
                # 1 corresponds to the time interval, where the channel is on
                if pulses[i, 0] != 0:

                    translation_array = pulses[i, 0]*np.concatenate( (np.zeros( 1*(pulses[i, 1] - min_pulse), dtype = np.int64), \
                        np.ones(1*(pulses[i, 2] - pulses[i, 1]), dtype = np.int64), \
                        np.zeros(1*(max_pulse - pulses[i, 2]), dtype = np.int64)), axis = None)
                
                    # appending each pulses individually
                    bit_array_pulses.append(translation_array)

                i += 1

            return bit_array_pulses

        elif self.test_flag == 'test':
            pulses = self.preparing_to_bit_pulse_pulser(np_array)

            #pulses = np_array
            #for index, element in enumerate(pulses):
            #    element[2] = element[1] + element[2]  

            max_pulse = np.amax(pulses[:,2])
            min_pulse = np.amin(pulses[:,1])

            #bit_array = np.zeros( max_pulse - 0*min_pulse, dtype = np.int64 )
            bit_array_pulses = []

            i = 0
            while i < len(pulses):
                # convert each pulse in an array of 0 and 1,
                # 1 corresponds to the time interval, where the channel is on
                if pulses[i, 0] != 0:

                    translation_array = pulses[i, 0]*np.concatenate( (np.zeros( pulses[i, 1] - min_pulse, dtype = np.int64), \
                        np.ones(pulses[i, 2] - pulses[i, 1], dtype = np.int64), \
                        np.zeros(max_pulse - pulses[i, 2], dtype = np.int64)), axis = None)
                
                    # summing arrays for each pulse into the finalbit_array
                    bit_array_pulses.append(translation_array)



                i += 1

            return bit_array_pulses

    def convert_to_bit_pulse_visualizer_final_instructions_pulser(self, np_array):
        """
        The same function optimized for using in pulser_visualize()
        in which we DO NOT split all area into subarrays if 
        there are > 2000 ns distance between pulses
        
        A constant shift in the first pulse is omitted.

        It is shown exactly the pulses we will have after convert_to_bit_pulse_pulser()

        Please note that channel numbers will be already joined if two channels are turned on
        simultaneously
        """

        if self.test_flag != 'test':
            #pulses = self.preparing_to_bit_pulse_pulser(np_array)
            pulses = np_array
            # convert back to channel, start, end
            # from channel, start, length
            for index, element in enumerate(pulses):
                element[2] = element[1] + element[2]  

            max_pulse = np.amax(pulses[:,2])
            min_pulse = np.amin(pulses[:,1]) - self.add_shift_pulser*0

            bit_array = np.zeros( max_pulse - min_pulse, dtype = np.int64 )
            bit_array_pulses = []

            i = 0
            while i < len(pulses):
                # convert each pulse in an array of 0 and 1,
                # 1 corresponds to the time interval, where the channel is on
                if pulses[i, 0] != 0:
                    translation_array = pulses[i, 0]*np.concatenate( (np.zeros( pulses[i, 1] - min_pulse, dtype = np.int64), \
                        np.ones(pulses[i, 2] - pulses[i, 1], dtype = np.int64), \
                        np.zeros(max_pulse - pulses[i, 2], dtype = np.int64)), axis = None)
                
                    # appending each pulses individually
                    bit_array_pulses.append(translation_array)

                i += 1

            return bit_array_pulses

        elif self.test_flag == 'test':
            #pulses = self.preparing_to_bit_pulse_pulser(np_array)
            pulses = np_array
            for index, element in enumerate(pulses):
                element[2] = element[1] + element[2]  

            max_pulse = np.amax(pulses[:,1])
            min_pulse = np.amin(pulses[:,1]) - self.add_shift_pulser*0

            bit_array = np.zeros( max_pulse - min_pulse, dtype = np.int64 )
            bit_array_pulses = []

            i = 0
            while i < len(pulses):
                # convert each pulse in an array of 0 and 1,
                # 1 corresponds to the time interval, where the channel is on
                if pulses[i, 0] != 0:
                    translation_array = pulses[i, 0]*np.concatenate( (np.zeros( pulses[i, 1] - min_pulse, dtype = np.int64), \
                        np.ones(pulses[i, 2] - pulses[i, 1], dtype = np.int64), \
                        np.zeros(max_pulse - pulses[i, 2], dtype = np.int64)), axis = None)
                
                # summing arrays for each pulse into the finalbit_array
                    bit_array_pulses.append(translation_array)

                i += 1

            return bit_array_pulses

    def instruction_pulse_pulser(self, np_array):
        """
        Final convertion to the pulse blaster instruction pulses
        It splits the bit_array into sequence of bit_arrays for individual pulses
        After that convert them into instructions [channel, start, length]
        
        Bit array should not start with nonzero elements

        It is used inside convert_to_bit_pulse_pulser()
        """
        if len(np_array) == 0:
            return []

        changes = np.where(np_array[:-1] != np_array[1:])[0] + 1
        
        boundaries = np.concatenate(([0], changes, [len(np_array)]))
        
        values = np_array[boundaries[:-1]]
        starts = boundaries[:-1]
        durations = np.diff(boundaries)
        
        return np.column_stack((values, starts, durations)).tolist()

    def add_amp_on_pulses_pulser(self, p_list):
        """
        A function that automatically add AMP_ON pulses with corresponding delays
        specified by switch_delay and amp_delay_pulser
        """
        if self.test_flag != 'test':
            if self.auto_defense_pulser == 'False':
                pass
            elif self.auto_defense_pulser == 'True':
                amp_on_list = []
                # for dealing with overlap of RECT_AWG pulse with MW; RECT_AWG should behaves the same as AMP_ON
                for index, element in enumerate(p_list):
                    if element[0] == 2**(self.channel_dict_pulser['MW']):
                        amp_on_list.append( [2**(self.channel_dict_pulser['AMP_ON']), element[1] - self.switch_delay_pulser, element[2] + self.amp_delay_pulser] )
                        #amp_on_list.append( [self.channel_dict_pulser['SHAPER'], element[1] - self.switch_shaper_delay, element[2] + self.shaper_delay] )
                    # AMP_ON and RECT_AWG coincide now
                    elif element[0] == 2**(self.channel_dict_pulser['AWG']):
                        amp_on_list.append( [2**(self.channel_dict_pulser['AMP_ON']), element[1] - self.switch_delay_pulser, element[2] + self.amp_delay_pulser] )
                        #amp_on_list.append( [self.channel_dict_pulser['SHAPER'], element[1] - self.switch_shaper_delay, element[2] + self.shaper_delay] )
                    else:
                        pass

                return np.asarray(amp_on_list)

        elif self.test_flag == 'test':
            if self.auto_defense_pulser == 'False':
                pass
            elif self.auto_defense_pulser == 'True':
                amp_on_list = []

                for index, element in enumerate(p_list):
                    if element[0] == 2**(self.channel_dict_pulser['MW']):
                        if (element[2] + self.amp_delay_pulser) - (element[1] - self.switch_delay_pulser) <= self.max_pulse_length_pulser:
                            amp_on_list.append( [2**(self.channel_dict_pulser['AMP_ON']), element[1] - self.switch_delay_pulser, element[2] + self.amp_delay_pulser] )
                            #amp_on_list.append( [self.channel_dict_pulser['SHAPER'], element[1] - self.switch_shaper_delay, element[2] + self.shaper_delay] )
                        else:
                            assert(1 == 2), 'Maximum available length (4980 ns) for AMP_ON pulse is reached'
                    # AMP_ON and RECT_AWG coincide now
                    elif element[0] == 2**(self.channel_dict_pulser['AWG']):
                        if element[2] - element[1]  <= self.max_pulse_length_pulser/2:
                            amp_on_list.append( [2**(self.channel_dict_pulser['AMP_ON']), element[1] - self.switch_delay_pulser, element[2] + self.amp_delay_pulser] )
                            #amp_on_list.append( [self.channel_dict_pulser['SHAPER'], element[1] - self.switch_shaper_delay, element[2] + self.shaper_delay] )
                        else:
                            assert(1 == 2), 'Maximum available length (4980 ns) for AMP_ON pulse is reached'

                    else:
                        pass

                return np.asarray(amp_on_list)

    def add_lna_protect_pulses_pulser(self, p_list):
        """
        A function that automatically add LNA_PROTECT and HPA_PROTECT pulses with corresponding delays
        specified by switch_delay_pulser and protect_delay_pulser
        """
        if self.test_flag != 'test':
            if self.auto_defense_pulser == 'False':
                pass
            elif self.auto_defense_pulser == 'True':
                lna_protect_list = []
                for index, element in enumerate(p_list):
                    if element[0] == 2**(self.channel_dict_pulser['MW']):
                        lna_protect_list.append( [2**(self.channel_dict_pulser['LNA_PROTECT']), element[1] - self.switch_protect_delay_pulser, element[2] + self.protect_delay_pulser] )
                        #lna_protect_list.append( [self.channel_dict_pulser['VIDEO_PROTECT'], element[1] - self.switch_protect_delay_pulser, element[2] + self.protect_delay_pulser] )
                    # LNA_PROTECT and RECT_AWG coincide in the start position but LNA is longer at protect_delay_pulser
                    elif element[0] == 2**(self.channel_dict_pulser['AWG']):
                        lna_protect_list.append( [2**(self.channel_dict_pulser['LNA_PROTECT']), element[1] - self.switch_protect_delay_pulser, element[2] - int(self.rect_awg_delay_pulser/self.timebase_pulser) + self.protect_awg_delay_pulser] )
                        #lna_protect_list.append( [self.channel_dict_pulser['VIDEO_PROTECT'], element[1] - self.switch_protect_delay_pulser, element[2] - int(self.rect_awg_delay_pulser/self.timebase_pulser) + self.protect_awg_delay_pulser] )
                    else:
                        pass

            return np.asarray(lna_protect_list)

        elif self.test_flag == 'test':
            if self.auto_defense_pulser == 'False':
                pass
            elif self.auto_defense_pulser == 'True':
                lna_protect_list = []
                for index, element in enumerate(p_list):
                    if element[0] == 2**(self.channel_dict_pulser['MW']):
                        lna_protect_list.append( [2**(self.channel_dict_pulser['LNA_PROTECT']), element[1] - self.switch_protect_delay_pulser, element[2] + self.protect_delay_pulser] )
                        #lna_protect_list.append( [self.channel_dict_pulser['VIDEO_PROTECT'], element[1] - self.switch_protect_delay_pulser, element[2] + self.protect_delay_pulser] )
                    # LNA_PROTECT and RECT_AWG coincide in the start position but LNA is longer at protect_delay_pulser
                    elif element[0] == 2**(self.channel_dict_pulser['AWG']):
                        lna_protect_list.append( [2**(self.channel_dict_pulser['LNA_PROTECT']), element[1] - self.switch_protect_delay_pulser, element[2] - int(self.rect_awg_delay_pulser/self.timebase_pulser) + self.protect_awg_delay_pulser] )
                        #lna_protect_list.append( [self.channel_dict_pulser['VIDEO_PROTECT'], element[1] - self.switch_protect_delay_pulser, element[2] - int(self.rect_awg_delay_pulser/self.timebase_pulser) + self.protect_awg_delay_pulser] )
                    else:
                        pass

                return np.asarray(lna_protect_list)

    def check_problem_pulses_amp_lna_pulser(self, p_list):
        """
        A function for checking whether there is a two
        close to each other AMP_ON or LNA_PROTECT pulses (less than 12 ns)
        If so pulse array is splitted into the problematic part and correct part

        Returns both specified parts for further convertion in shich problematic part
        are joined using check_short_pulses_pulser() and joining_pulses_pulser()
        """
        if self.auto_defense_pulser == 'False':
            pass
        elif self.auto_defense_pulser == 'True':
            rows = p_list.tolist()
            problem_list = []
            # memorize index of problem elements
            problem_index = set()

            # there STILL can be errors
            # now compare two consequent pulses (end and start + 1)
            for index in range(len(rows) - 1):
                # minimal_distance_amp_lna_pulser is 0 ns now
                if rows[index + 1][1] - rows[index][2] < self.minimal_distance_amp_lna_pulser:
                    problem_list.append(rows[index])
                    problem_list.append(rows[index + 1])
                    # memorize indexes of the problem pulses
                    problem_index.add(index)
                    problem_index.add(index + 1)

            # delete problem pulses from no_problem_list
            no_problem_list = [row for index, row in enumerate(rows) if index not in problem_index]

            # for not returning an empty list
            # the same conditions are used in preparing_to_bit_pulse_pulser()
            if len(problem_list) == 0:
                return self.delete_duplicates_pulser(np.asarray(no_problem_list)), np.array([[0]])
            elif len(no_problem_list) == 0:
                return np.array([[0]]), self.delete_duplicates_pulser(np.asarray(problem_list))
            else:
                return self.delete_duplicates_pulser(np.asarray(no_problem_list)), self.delete_duplicates_pulser(np.asarray(problem_list))

    def convert_to_bit_pulse_amp_lna_pulser(self, p_list, channel):
        """
        A function to calculate in which time interval
        two or more different channels are on.
        All the pulses converted in an bit_array of 0 and 1, where
        1 corresponds to the time interval when the channel is on.
        The size of the bit_array is determined by the total length
        of the full pulse sequence.
        Finally, a bit_array is multiplied by a ch in order to
        calculate CH instructions for SpinAPI.
        
        It is used to check (check_short_pulses_pulser()) whether there are two AMP_ON or LNA_PROTECT pulses
        with the distanse less than 12 ns between them
        If so they are combined in one pulse by joining_pulses_pulser()

        Generally, this function is close to convert_to_bit_pulse_pulser() and other convertion
        functions
        """
        if self.auto_defense_pulser == 'False':
            pass
        elif self.auto_defense_pulser == 'True':
            return self.process_pulses(p_list, channel)

    def process_pulses(self, p_list, channel):
        if len(p_list) == 0:
            return np.empty((0, 3), dtype=np.int64)

        threshold = (
            self.min_pulse_length_pulser + self.minimal_distance_amp_lna_pulser
        )

        sort_idx = p_list[:, 1].argsort()
        p_sorted = p_list[sort_idx]

        starts = p_sorted[:, 1]
        stops = p_sorted[:, 2]

        max_stops = np.maximum.accumulate(stops)

        gaps = starts[1:] > (max_stops[:-1] + threshold)

        group_starts = np.concatenate(([True], gaps))
        group_ends = np.concatenate((gaps, [True]))

        final_starts = starts[group_starts]
        final_stops = max_stops[group_ends]

        channel_power_of_two = 1 << channel
        final_channels = np.full_like(final_starts, channel_power_of_two)

        return np.column_stack((final_channels, final_starts, final_stops))

    def change_pulse_settings_pulser(self, parameter, delay):
        """
        A special function for parsing some parameter (i.e. start, length) value from the pulse
        and changing them according to specified delay

        It is used in phase cycling
        """
        if self.test_flag != 'test':
            temp = parameter.split(' ')
            if temp[1] in self.timebase_dict:
                flag = self.timebase_dict[temp[1]]
                par_st = int(float((temp[0]))*flag + delay)
                new_parameter = str( self.round_to_closest(par_st, 3.2) ) + ' ns'

            return new_parameter

        elif self.test_flag == 'test':
            temp = parameter.split(' ')
            if temp[1] in self.timebase_dict:
                flag = self.timebase_dict[temp[1]]
                par_st = int(float((temp[0]))*flag + delay)
                new_parameter = str( self.round_to_closest(par_st, 3.2) ) + ' ns'
            else:
                assert(1 == 2), 'Incorrect time dimension (ns, us, ms, s)'

            return new_parameter

    def power_of_two_pulser(self, value):
        powers = []
        i = 1

        while i <= value:
            if i & value:
                powers.append( i )
            i <<= 1

        return np.log2( powers ).astype(int)

    def round_to_closest(self, x, y):
        """
        A function to round x to divisible by y
        """
        return round(( y * ( ( x // y ) + (round(x % y, 2) > 0) ) ), 1)

    def awg_time_resolution(self, resolution = '3.2 ns'):
        """
        Set the effective time grid for AWG pulse timing (start / length /
        delta_start / length_increment of TRIGGER_AWG and awg_pulse() pulses).
        awg_time_resolution('0.8 ns') enables one-DAC-sample steps: the TTL
        trigger/gate stays on the 3.2 ns pulser grid and the sub-tick
        remainder is produced by leading zero samples in the DAC buffer.
        Call it BEFORE defining pulses. Default is '3.2 ns'.
        """
        if self.test_flag != 'test':
            if resolution in ('3.2 ns', '0.8 ns'):
                self.awg_grid_ns = float(resolution.split(' ')[0])
            else:
                general.message('Incorrect AWG time resolution; only 3.2 ns and 0.8 ns are available')
        elif self.test_flag == 'test':
            assert resolution in ('3.2 ns', '0.8 ns'), 'Incorrect AWG time resolution; only 3.2 ns and 0.8 ns are available'
            self.awg_grid_ns = float(resolution.split(' ')[0])

    def time_to_ns_pulser(self, time_str):
        """
        Convert a '<float> <unit>' time string to a ns float
        """
        temp = time_str.split(' ')
        return float(temp[0]) * self.timebase_dict[temp[1]]

    def _trigger_gate_ticks(self, start_str, length_str):
        """
        Decompose a TRIGGER_AWG pulse (start already trigger_awg_shift-
        subtracted, as stored in pulse_array_pulser) into the TTL gate and
        the DAC front pad:
          t0 = floor(start / 3.2)          gate start, 3.2 ns ticks
          t1 = ceil((start + length)/3.2)  gate end, 3.2 ns ticks
          k  = start_samples - 4*t0        leading zero DAC samples, 0..3
        On the 3.2 ns grid this reproduces time_to_ticks_pulser() exactly
        (k = 0, t1 - t0 = ceil(length/3.2)); ns values on the 0.8 ns grid
        convert to integer DAC samples exactly (x1.25).
        """
        s_smp = int(round(self.time_to_ns_pulser(start_str) * self.sample_rate_awg / 1000))
        l_smp = int(round(self.time_to_ns_pulser(length_str) * self.sample_rate_awg / 1000))
        t0 = s_smp // 4
        t1 = -((-(s_smp + l_smp)) // 4)
        return t0, t1, s_smp - 4 * t0

    def _sub_tick_residue(self, time_str):
        """
        DAC-sample residue (0..3) of a time string relative to the 3.2 ns
        tick grid; 0 for every on-grid value. A change of this residue means
        the DAC buffer padding must be rebuilt (see pulser_shift /
        pulser_redefine_start).
        """
        return int(round(self.time_to_ns_pulser(time_str) * self.sample_rate_awg / 1000)) % 4

    def _pulser_name_grid(self, name, move = True):
        """
        Active snap grid (ns) for a named pulser pulse: the AWG grid for
        TRIGGER_AWG / 'AWG' entries (and, for values that MOVE the pulse —
        start / delta_start — also DETECTION, whose sub-tick window start is
        corrected at readout), the 3.2 ns pulser grid otherwise
        """
        channels = ('TRIGGER_AWG', 'AWG', 'DETECTION') if move else ('TRIGGER_AWG', 'AWG')
        for pulse in self.pulse_array_pulser:
            if pulse['name'] == name:
                if pulse['channel'] in channels:
                    return self.awg_grid_ns
                break
        return self.timebase_pulser

    def _det_residue_samples(self):
        """
        Current DETECTION-pulse sub-tick residue in DAC samples (0..3);
        0 whenever the detection start sits on the 3.2 ns grid
        """
        for pulse in self.pulse_array_pulser:
            if pulse['channel'] == 'DETECTION':
                return self._sub_tick_residue(pulse['start'])
        return 0

    def _det_shifts_pts(self, lo, hi):
        """
        Per-row window shift (in points of 0.4 * decimation ns) for data rows
        lo..hi. The detection TTL window start is floored to the 3.2 ns grid,
        so the nominal window content sits residue*0.8 ns LATER in the
        captured row; the readout compensates by shifting the integration
        slice / trace by this many points. Returns None when every shift is
        zero — the historical, correction-free path.
        """
        if not self.det_residual_by_nid:
            return None
        dec = int(getattr(self, '_acc_dec', self.dec_coef))
        shifts = np.zeros(hi - lo, dtype=np.intp)
        warn = False
        if getattr(self, 'l_mode', 0) == 1:
            # live mode: the sequence is static within a call and pack ids
            # do not map onto snapshot rows -- use the current residue
            r = self._det_residue_samples()
            if r:
                pts2 = 2 * r
                warn = bool(pts2 % dec)
                shifts[:] = (pts2 + dec // 2) // dec
        else:
            for row in range(lo, hi):
                # rows are phase-combined POINT indices; packs are per phase
                r = self.det_residual_by_nid.get(row * self._det_rows_phases, 0)
                if r:
                    pts2 = 2 * r  # residue * 0.8 ns in 0.4 ns ADC points
                    if pts2 % dec:
                        warn = True
                    shifts[row - lo] = (pts2 + dec // 2) // dec
        if warn and not self._det_fine_warned:
            self._det_fine_warned = 1
            general.message('Decimation 4 cannot represent a 0.8/2.4 ns detection residual exactly; the window shift is rounded to the 1.6 ns point grid. Use decimation 1 or 2 for 0.8 ns detection sweeps')
        if not shifts.any():
            return None
        return shifts

    def _window_sum(self, di, dq, lo, hi, scale):
        """
        Integration over [win_left:win_right] for rows lo..hi, per-row
        shifted by the detection sub-tick residual. Byte-identical to the
        historical np.sum when no residual is present.
        """
        wl, wr = self.win_left, self.win_right
        shifts = self._det_shifts_pts(lo, hi)
        if shifts is None:
            return (np.sum(di[lo:hi, wl:wr], axis=1) * scale,
                    np.sum(dq[lo:hi, wl:wr], axis=1) * scale)
        n = di.shape[1]
        res_i = np.empty(hi - lo, dtype=np.float64)
        res_q = np.empty(hi - lo, dtype=np.float64)
        for s in np.unique(shifts):
            m = np.nonzero(shifts == s)[0]
            l = min(wl + int(s), n)
            r = min(wr + int(s), n)
            if (r - l) < (wr - wl) and not self._det_fine_edge_warned:
                self._det_fine_edge_warned = 1
                general.message('Integration window shifted past the detection window edge; keep at least 2.4 ns of margin between Window right and the detection pulse length')
            res_i[m] = np.sum(di[lo:hi][m][:, l:r], axis=1) * scale
            res_q[m] = np.sum(dq[lo:hi][m][:, l:r], axis=1) * scale
        return res_i, res_q

    def _align_det_rows(self, di, dq, lo = 0):
        """
        Full-trace mode: shift each row LEFT by its detection sub-tick
        residual so the echo sits where an un-floored window would put it
        (rows di/dq are the slice starting at absolute row `lo`). The last
        (residue*0.8 ns) points were never captured and are zero-filled.
        Returns the inputs unchanged when no residual is present.
        """
        shifts = self._det_shifts_pts(lo, lo + di.shape[0])
        if shifts is None:
            return di, dq
        ai = np.zeros_like(di)
        aq = np.zeros_like(dq)
        n = di.shape[1]
        for s in np.unique(shifts):
            m = np.nonzero(shifts == s)[0]
            s = int(s)
            if s == 0:
                ai[m] = di[m]
                aq[m] = dq[m]
            else:
                ai[m, :n - s] = di[m][:, s:]
                aq[m, :n - s] = dq[m][:, s:]
        return ai, aq

    def gen_GIM_words(self, spinapi):
        """
        A function to create GIM words from old PB_ESR_Pro instructions
        """
        sa = np.array(spinapi)

        duration         = sa[1:, -1]
        range_time       = duration & 0xFFFF
        range_time_tail  = duration >> 16

        qqq       = sa[1:, 0]
        qqq[-1]  |= (1 << 15)

        n  = len(qqq)
        kk = np.zeros(n * 8, dtype=np.uint32)
        kk[0::8] = (range_time << 16) | qqq
        kk[1::8] = range_time_tail

        self._gim_buffer = kk
        self.data_buf_IP_GIM_brd = len(kk), kk.ctypes.data_as(ctypes.POINTER(ctypes.c_int32))

    def awg_update_test(self):
        """
        Function that can be used for tests instead of awg_update()
        """
        if self.test_flag != 'test':
            if self.reset_count_awg == 0 or self.shift_count_awg == 1 or self.increment_count_awg == 1 or self.setting_change_count_awg == 1:
                buf1, buf2 = self.define_buffer_single_joined_awg()
                #general.message( buf1 )
                xs = 0.8 * np.arange(len(buf1))
                general.plot_1d('Buffer_single', xs, (buf1.real, buf2.real), label = 'ch0 or ch1')
                
                #self.reset_count_awg = 1
                #self.shift_count_awg = 0
                #self.increment_count_awg = 0
                #self.setting_change_count_awg = 0

            else:
                pass

        elif self.test_flag == 'test':

            if self.reset_count_awg == 0 or self.shift_count_awg == 1 or self.increment_count_awg == 1 or self.setting_change_count_awg == 1:
                buf = self.define_buffer_single_joined_awg()[0]

                #self.reset_count_awg = 1
                #self.shift_count_awg = 0
                #self.increment_count_awg = 0
                #self.setting_change_count_awg = 0

            else:
                pass

    def convertion_to_numpy_awg(self, p_array):
        """
        Convertion of the pulse_array into numpy array in the form of
        [channel_number, function, frequency, phase, length, sigma, start, delta_start, amp]
        channel_number is from self.channel_dict_awg
        function is from self.function_dict_awg
        frequency is a pulse frequency in MHz; or a tuple (center_freq, sweep_freq) for WURST pulse
        phase is a pulse phase in rad
        length is a pulse length in sample rate
        sigma is a pulse sigma in sample rate
        start is a pulse start in sample rate forjoined pulses in 'Single'
        delta_start is a pulse delta start in sample rate forjoined pulses in 'Single'
        amp is an additional amplification coefficient to adjust pulse amplitudes
        n is a special coefficient for WURST and SECH/TANH pulses determining the steepness of the amplitude function
        b (in ns^-1); special coefficient for SECH/TANH pulse determining the truncation parameter

        The numpy array is sorted according to channel number
        """
        if self.test_flag != 'test':
            i = 0
            pulse_temp_array = []
            num_pulses = len( p_array )
            while i < num_pulses:
                # get channel number
                ch = p_array[i]['channel']
                if ch in self.channel_dict_awg:
                    ch_num = self.channel_dict_awg[ch]

                # get function
                fun = p_array[i]['function']
                if fun in self.function_dict_awg:
                    func = self.function_dict_awg[fun]
                
                # get length
                leng = p_array[i]['length']

                if leng[-2:] == 'ns':
                    leng_time = int( ceil(round( (float(leng[:-3])*self.sample_rate_awg / 1000), 1) ) )
                elif leng[-2:] == 'us':
                    leng_time = int( ceil(round( (float(leng[:-3])*1000*self.sample_rate_awg / 1000), 1) ) )
                elif leng[-2:] == 'ms':
                    leng_time = int( ceil(round( (float(leng[:-3])*1000000*self.sample_rate_awg / 1000), 1) ) )
                elif leng[-2:] == 's':
                    leng_time = int( ceil(round( (float(leng[:-3])*1000000000*self.sample_rate_awg / 1000), 1) ) )

                # get frequency
                freq = p_array[i]['frequency']
                if func != 4 and func != 5 and func != 7: # 4 is WURST; 7 is TEST2; 5 is SECH/TANH
                    freq_mhz = int(float(freq[:-3]))
                else:
                    # for WURST and SECH/TANH convert center_freq; sweep_freq to start_freq; end_freq
                    cen = float(freq[0][:-3])
                    sw = float(freq[1][:-3])
                    freq_mhz = [  ( 2 * cen - sw ) / 2, ( 2 * cen + sw ) / 2 ]

                # get phase
                phase = float(p_array[i]['phase'])

                # get sigma
                sig = p_array[i]['sigma']

                if sig[-2:] == 'ns':
                    sig_time = int( ceil(round( (float(sig[:-3])*self.sample_rate_awg / 1000), 1) ) )
                elif sig[-2:] == 'us':
                    sig_time = int( ceil(round( (float(sig[:-3])*1000*self.sample_rate_awg / 1000), 1) ) )
                elif sig[-2:] == 'ms':
                    sig_time = int( ceil(round( (float(sig[:-3])*1000000*self.sample_rate_awg / 1000), 1) ) )
                elif sig[-2:] == 's':
                    sig_time = int( ceil(round( (float(sig[:-3])*1000000000*self.sample_rate_awg / 1000), 1) ) )

                # get start
                st = p_array[i]['start']

                if st[-2:] == 'ns':
                    st_time = int( ceil(round((float(st[:-3])*self.sample_rate_awg / 1000), 1) ) )
                elif st[-2:] == 'us':
                    st_time = int( ceil(round((float(st[:-3])*1000*self.sample_rate_awg / 1000), 1) ) )
                elif st[-2:] == 'ms':
                    st_time = int( ceil(round((float(st[:-3])*1000000*self.sample_rate_awg / 1000), 1) ) )
                elif st[-2:] == 's':
                    st_time = int( ceil(round((float(st[:-3])*1000000000*self.sample_rate_awg / 1000), 1) ) )

                # get delta_start
                del_st = p_array[i]['delta_start']

                if del_st[-2:] == 'ns':
                    del_st_time = int( ceil(round((float(del_st[:-3])*self.sample_rate_awg / 1000), 1) ) )
                elif del_st[-2:] == 'us':
                    del_st_time = int( ceil(round((float(del_st[:-3])*1000*self.sample_rate_awg / 1000), 1) ) )
                elif del_st[-2:] == 'ms':
                    del_st_time = int( ceil(round((float(del_st[:-3])*1000000*self.sample_rate_awg / 1000), 1) ) )
                elif del_st[-2:] == 's':
                    del_st_time = int( ceil(round((float(del_st[:-3])*1000000000*self.sample_rate_awg / 1000), 1) ) )

                # get amp
                amp = float(p_array[i]['amp'])

                # get n
                n_wurst = float(p_array[i]['n'])

                # get b
                b_sech = float(p_array[i]['b'])

                # creating converted array
                pulse_temp_array.append( (ch_num, func, freq_mhz, phase, leng_time, sig_time, st_time, del_st_time, amp, n_wurst, b_sech) )

                i += 1

            # should be sorted according to channel number for corecct splitting into subarrays
            return np.asarray(sorted(pulse_temp_array, key = lambda x: ( int(x[0]), int(x[6]) ) ), dtype = "object") #, dtype = np.int64 

        elif self.test_flag == 'test':
            i = 0
            pulse_temp_array = []
            num_pulses = len( p_array )
            while i < num_pulses:
                # get channel number
                ch = p_array[i]['channel']
                if ch in self.channel_dict_awg:
                    ch_num = self.channel_dict_awg[ch]

                # get function
                fun = p_array[i]['function']
                if fun in self.function_dict_awg:
                    func = self.function_dict_awg[fun]
                
                # get length
                leng = p_array[i]['length']

                if leng[-2:] == 'ns':
                    leng_time = int( ceil(round((float(leng[:-3])*self.sample_rate_awg / 1000), 1) ) )
                elif leng[-2:] == 'us':
                    leng_time = int( ceil(round((float(leng[:-3])*1000*self.sample_rate_awg / 1000), 1) ) )
                elif leng[-2:] == 'ms':
                    leng_time = int( ceil(round((float(leng[:-3])*1000000*self.sample_rate_awg / 1000), 1) ) )
                elif leng[-2:] == 's':
                    leng_time = int( ceil(round((float(leng[:-3])*1000000000*self.sample_rate_awg / 1000), 1) ) )

                # get frequency
                freq = p_array[i]['frequency']
                if func != 4 and func != 5 and func != 7: # 4 is WURST; 5 is SECH/TANH 7 is TEST2:
                    freq_mhz = int(float(freq[:-3]))
                else:
                    # for WURST convert center_freq; sweep_freq to start_freq; end_freq
                    cen = float(freq[0][:-3])
                    sw = float(freq[1][:-3])
                    freq_mhz = [  ( 2 * cen - sw ) / 2, ( 2 * cen + sw ) / 2 ]

                # get phase
                phase = float(p_array[i]['phase'])

                # get sigma
                sig = p_array[i]['sigma']

                if sig[-2:] == 'ns':
                    sig_time = int( ceil(round((float(sig[:-3])*self.sample_rate_awg / 1000), 1) ) )
                elif sig[-2:] == 'us':
                    sig_time = int( ceil(round((float(sig[:-3])*1000*self.sample_rate_awg / 1000), 1) ) )
                elif sig[-2:] == 'ms':
                    sig_time = int( ceil(round((float(sig[:-3])*1000000*self.sample_rate_awg / 1000), 1) ) )
                elif sig[-2:] == 's':
                    sig_time = int( ceil(round((float(sig[:-3])*1000000000*self.sample_rate_awg / 1000), 1) ) )

                # get start
                st = p_array[i]['start']

                if st[-2:] == 'ns':
                    st_time = int( ceil(round((float(st[:-3])*self.sample_rate_awg / 1000), 1) ) )
                elif st[-2:] == 'us':
                    st_time = int( ceil(round((float(st[:-3])*1000*self.sample_rate_awg / 1000), 1) ) )
                elif st[-2:] == 'ms':
                    st_time = int( ceil(round((float(st[:-3])*1000000*self.sample_rate_awg / 1000), 1) ) )
                elif st[-2:] == 's':
                    st_time = int( ceil(round((float(st[:-3])*1000000000*self.sample_rate_awg / 1000), 1) ) )

                # get delta_start
                del_st = p_array[i]['delta_start']

                if del_st[-2:] == 'ns':
                    del_st_time = int( ceil(round((float(del_st[:-3])*self.sample_rate_awg / 1000), 1) ) )
                elif del_st[-2:] == 'us':
                    del_st_time = int( ceil(round((float(del_st[:-3])*1000*self.sample_rate_awg / 1000), 1) ) )
                elif del_st[-2:] == 'ms':
                    del_st_time = int( ceil(round((float(del_st[:-3])*1000000*self.sample_rate_awg / 1000), 1) ) )
                elif del_st[-2:] == 's':
                    del_st_time = int( ceil(round((float(del_st[:-3])*1000000000*self.sample_rate_awg / 1000), 1) ) )

                # get amp
                amp = float(p_array[i]['amp'])

                # get n
                n_wurst = float(p_array[i]['n'])

                # get b
                b_sech = float(p_array[i]['b'])

                # creating converted array
                pulse_temp_array.append( ( ch_num, func, freq_mhz, phase, leng_time, sig_time, st_time, del_st_time, amp, n_wurst, b_sech ) )

                i += 1

            # should be sorted according to channel number for corecct splitting into subarrays
            return np.asarray(sorted(pulse_temp_array, key = lambda x: ( int(x[0]), int(x[6]) ) ), dtype="object") #, dtype = np.int64

    def splitting_acc_to_channel_awg(self, np_array):
        """
        A function that splits pulse array into
        several array that have the same channel
        I.E. [[0, 0, 10, 70, 10, 16], [0, 0, 20, 70, 10, 16]]
        -> [array([0, 0, 10, 70, 10, 16], [0, 0, 20, 70, 10, 16])]
        Input array should be sorted
        """
        if self.test_flag != 'test':
            # according to 0 element (channel number)
            #answer = np.split(np_array, np.where(np.diff(np_array[:,0]))[0] + 1)
            mask = np_array[:-1, 0] != np_array[1:, 0]
            indices = np.where(mask)[0] + 1
            return np.split(np_array, indices)
            #return answer

        elif self.test_flag == 'test':
            # according to 0 element (channel number)
            try:
                #answer = np.split(np_array, np.where(np.diff(np_array[:,0]))[0] + 1)
                mask = np_array[:-1, 0] != np_array[1:, 0]
                indices = np.where(mask)[0] + 1
            except IndexError:
                assert( 1 == 2 ), 'No AWG pulses are defined'

            return np.split(np_array, indices)

    def closest_power_of_two_awg(self, x):
        """
        A function to round card memory or sequence segments
        """
        return int( 2**int(log2(x - 1) + 1 ) )
    
    def preparing_buffer_single_awg(self):
        """
        A function to prepare everything for buffer filling in the 'Single' mode
        Return pulses
        """
        if self.test_flag != 'test':
            
            pulses = self.splitting_acc_to_channel_awg( self.convertion_to_numpy_awg(self.pulse_array_awg) )
            return pulses

        elif self.test_flag == 'test':

            pulses = self.splitting_acc_to_channel_awg( self.convertion_to_numpy_awg(self.pulse_array_awg) )
            return pulses

    def has_overlap(self, intervals):
        if len(intervals) <= 1:
            return False
            
        intervals = np.asarray(intervals)
        
        starts = intervals[intervals[:, 1].argsort(), 1]
        ends = intervals[intervals[:, 1].argsort(), 2]
        
        return np.any(starts[1:] < ends[:-1])

    def define_buffer_single_joined_awg(self):
        """
        Define and fill the buffer in 'Single Joined' mode;
        
        Every even index is a new data sample for CH0,
        Every odd index is a new data sample for CH1.

        Second channel will be filled automatically
        """
        # pulses are in a form [channel_number, function, frequency, phase, length, sigma, start, delta_start, amp, n_wurst, b_sech] 
        #                      [0,              1,        2,         3,      4,     5,      6,    7,           8,   9,       10    ]
        
        split_pulse_array = self.splitting_acc_to_channel_pulser( self.convertion_to_numpy_pulser( self.pulse_array_pulser ) )
        tr_awg_array = split_pulse_array[0]
        tr_awg_array[:,1:3] -= int( self.constant_shift_pulser - self.trigger_awg_shift / self.timebase_pulser )
        tr_awg_array[:,1:3] *= 4
        self.overlap_flag = self.has_overlap(tr_awg_array)

        #general.message_test(tr_awg_array)
        # TRIGGER_AWG pulses: [[   1,   0, 400], [   1, 400, 456], [   1, 680, 700], [   1,2760,2816]]

        # Per-gate segment layout. With the 0.8 ns AWG grid a waveform sits
        # k (0..3) DAC samples inside its TTL gate (leading zero samples) and
        # the gate segment is padded to whole 3.2 ns ticks at the back, so
        # each segment stays 4*ticks samples long. trig_info rows are
        # (gate_start_samples, k_pad, waveform_samples, segment_samples),
        # sorted by the gate start IN SAMPLES so the order matches the AWG
        # waveforms below (which convertion_to_numpy_awg sorts by start — the
        # same monotonic quantity, offset by a constant trigger_awg_shift;
        # sorting by samples, not the floored tick, avoids a mispairing when
        # two gates share a tick but start at different sub-tick offsets).
        # Only built on the fine grid: on the 3.2 ns grid k_pad = 0 and
        # segment == length for every pulse, so an empty trig_info takes the
        # historical back-to-back fallback below (byte-identical output).
        trig_info = []
        if self.awg_grid_ns != self.timebase_pulser:
            for p in self.pulse_array_pulser:
                if p['channel'] == 'TRIGGER_AWG':
                    t0, t1, k_pad = self._trigger_gate_ticks(p['start'], p['length'])
                    s_smp = int(round(self.time_to_ns_pulser(p['start']) * self.sample_rate_awg / 1000))
                    l_smp = int(round(self.time_to_ns_pulser(p['length']) * self.sample_rate_awg / 1000))
                    trig_info.append((s_smp, k_pad, l_smp, 4 * (t1 - t0)))
            trig_info.sort(key = lambda r: r[0])

        pulses = self.preparing_buffer_single_awg() # 0.2-0.3 ms
        # only ch0 pulses are analyzed
        # ch1 will be generated automatically with shifted phase
        arguments_array = [[], [], [], [], [], [], [], [], [], []]
        for element in pulses[0]:
            # collect arguments in special array for further handling
            arguments_array[0].append(int(element[1]))     #   0    type; 0 is SINE; 1 is GAUSS; 2 is SINC; 3 is BLANK, 4 is WURST, 5 is SECH/TANH
            arguments_array[1].append(element[6])          #   1    start
            arguments_array[2].append(element[7])          #   2    delta_start
            arguments_array[3].append(element[4])          #   3    length
            arguments_array[4].append(element[3])          #   4    phase
            arguments_array[5].append(element[5])          #   5    sigma
            arguments_array[6].append(element[2])          #   6    frequency
            arguments_array[7].append(element[8])          #   8    amp coefficient
            arguments_array[8].append(element[9])          #   9    n
            arguments_array[9].append(element[10])         #   10   b

        # convert everything in samples
        pulse_phase_np        = np.asarray(arguments_array[4])
        pulse_start_smp       = (np.asarray(arguments_array[1])).astype('int64')
        pulse_delta_start_smp = (np.asarray(arguments_array[2])).astype('int64')
        pulse_length_smp      = (np.asarray(arguments_array[3])).astype('int64')
        pulse_sigma_smp       = np.asarray(arguments_array[5])
        pulse_frequency       = np.asarray(arguments_array[6], dtype=object)
        pulse_amp             = np.asarray(arguments_array[7])
        pulse_n_wurst         = np.asarray(arguments_array[8])
        pulse_b_sech          = np.asarray(arguments_array[9])

        # for ch1 phase is automatically shifted by self.phase_shift_ch1_seq_mode_awg
        norm_c = self.maxCAD_awg / self.amplitude_max_awg  # 32767 - 260 mV MAX

        # the gates pair with the waveforms only when they match 1:1 in count
        # and length; otherwise fall back to the historical layout, which can
        # not represent sub-tick (0.8 ns grid) offsets
        trig_ok = ( len(trig_info) == len(pulse_length_smp) and
                    all(r[2] == int(l) for r, l in zip(trig_info, pulse_length_smp)) )
        if not trig_ok and any(r[1] != 0 or r[2] != r[3] for r in trig_info):
            if self.test_flag == 'test':
                assert (1 == 2), 'Sub-tick (0.8 ns grid) AWG timing requires a one-to-one TRIGGER_AWG/AWG pulse pairing with equal lengths'
            else:
                general.message('Sub-tick (0.8 ns grid) AWG timing requires a one-to-one TRIGGER_AWG/AWG pulse pairing; falling back to the 3.2 ns buffer layout')

        if trig_ok:
            total_samples = int(sum(r[3] for r in trig_info))
        else:
            total_samples = np.sum(pulse_length_smp)
        # samples are y + j*y_q: y_q is the same waveform with the carrier shifted by +90 deg
        quad = lambda x: 1j * np.exp(-1j * x)
        channel_1 = np.zeros(total_samples, dtype=np.complex64)
        channel_2 = np.zeros(total_samples, dtype=np.complex64)
        current_pos = 0

        for index, element in enumerate(arguments_array[0]):

            length = int(pulse_length_smp[index])
            if trig_ok:
                k_pad, segment = trig_info[index][1], trig_info[index][3]
            else:
                k_pad, segment = 0, length

            # A pulse's waveform does not depend on its position in the packed
            # buffer, but across phase cycling / delay sweeps the same samples
            # are recomputed on every rebuild. Cache the waveforms keyed by all
            # waveform-defining parameters and paste at the current position;
            # any parameter change gives a new key, so a stale entry is never
            # served. Overlap merging (post_process_overlap) runs downstream on
            # the freshly assembled buffer every call, so caching stays valid
            # for overlapping TRIGGER_AWG windows as well.
            key = None
            if element in (0, 1, 2, 4, 5):
                freq = pulse_frequency[index]
                freq_key = tuple(freq) if isinstance(freq, (list, tuple, np.ndarray)) else float(freq)
                key = (element, length, float(pulse_phase_np[index]), freq_key, float(pulse_sigma_smp[index]), \
                       float(pulse_amp[index]), float(pulse_n_wurst[index]), float(pulse_b_sech[index]), \
                       self.sample_rate_awg, self.amplitude_0_awg, self.amplitude_1_awg, self.cor_version_awg, self.iq_cal_on_awg)
                cached = self.waveform_cache_awg.get(key)
                if cached is not None:
                    channel_1[current_pos + k_pad : current_pos + k_pad + length] = cached[0]
                    channel_2[current_pos + k_pad : current_pos + k_pad + length] = cached[1]
                    current_pos += segment
                    continue

            y1 = y2 = None
            if element == 0:  # 'SINE'
                n = np.arange(length)
                phase_arg = 2 * np.pi * n * pulse_frequency[index] / self.sample_rate_awg
                dph, s0, s1 = self._iq_cal_awg(pulse_frequency[index])

                y1 = (norm_c * self.amplitude_0_awg * s0 / pulse_amp[index] *
                      quad(phase_arg + pulse_phase_np[index]))
                y2 = (norm_c * self.amplitude_1_awg * s1 / pulse_amp[index] *
                      quad(phase_arg + pulse_phase_np[index] + self.phase_shift_ch1_seq_mode_awg + dph))

            elif element == 1: # GAUSS
                sigma = pulse_sigma_smp[index]
                x_mean = length / 2
                n = np.arange(length)

                phase_arg = 2 * np.pi * n * pulse_frequency[index] / self.sample_rate_awg
                envelope = np.exp(-0.5 * ((n - x_mean) / sigma)**2)
                dph, s0, s1 = self._iq_cal_awg(pulse_frequency[index])

                y1 = (norm_c * self.amplitude_0_awg * s0 / pulse_amp[index] *
                      quad(phase_arg + pulse_phase_np[index]) * envelope)
                y2 = (norm_c * self.amplitude_1_awg * s1 / pulse_amp[index] *
                      quad(phase_arg + pulse_phase_np[index] + self.phase_shift_ch1_seq_mode_awg + dph) * envelope)

            elif element == 2: # SINC
                sigma = pulse_sigma_smp[index]
                x_mean = length / 2

                n = np.arange(length)

                phase_arg = 2 * np.pi * n * pulse_frequency[index] / self.sample_rate_awg
                envelope = np.sinc(2 * (n - x_mean) / sigma)

                dph, s0, s1 = self._iq_cal_awg(pulse_frequency[index])
                amp_scale_0 = norm_c * self.amplitude_0_awg * s0 / pulse_amp[index]
                amp_scale_1 = norm_c * self.amplitude_1_awg * s1 / pulse_amp[index]

                y1 = amp_scale_0 * quad(phase_arg + pulse_phase_np[index]) * envelope
                y2 = amp_scale_1 * quad(phase_arg + pulse_phase_np[index] + self.phase_shift_ch1_seq_mode_awg + dph) * envelope

            elif element == 3: # BLANK
                pass

            elif element == 4: # WURST
                # at = A*( 1 - abs( sin(pi*(t-tp/2)/tp) )^n )
                # ph = 2*pi*(Fstr*t + 0.5*( Ffin - Fstr )*t^2/tp )
                # WURST = at*sin(ph + phase_0)
                n_wurst = pulse_n_wurst[index]
                f_start = pulse_frequency[index][0]
                f_end = pulse_frequency[index][1]

                x_mean = length / 2

                # resonator-profile predistortion (measured or ideal RLC); c is
                # the per-sample amplitude factor, ph_cor the phase correction.
                # The ABSOLUTE mid-point is passed so that the frequency axis
                # inside the helper (x_mean - pulse_start = length/2) does not
                # depend on the pulse position (as in Spectrum_M4I_6631_X8).
                c, ph_cor = self.awg_resonator_correction(length, pulse_start_smp[index] + x_mean,
                    pulse_start_smp[index], f_start, f_end, pulse_amp[index])
                #general.plot_1d( 'C', np.arange(0, length ), np.atleast_1d(c) )

                n = np.arange(length)
                envelope = (1 - np.abs(np.sin(np.pi * (n - length/2) / length))**n_wurst) * c

                t = n / self.sample_rate_awg
                T_p = length / self.sample_rate_awg

                phase_chirp = 2 * np.pi * (f_start * t + 0.5 * (f_end - f_start) / T_p * t**2)

                common_phase = phase_chirp + pulse_phase_np[index] + ph_cor
                # instantaneous frequency of phase_chirp (ph_cor not included)
                dph, s0, s1 = self._iq_cal_awg(f_start + (f_end - f_start) * n / length)

                y1 = (norm_c * self.amplitude_0_awg * s0 / pulse_amp[index] *
                      envelope * quad(common_phase))
                y2 = (norm_c * self.amplitude_1_awg * s1 / pulse_amp[index] *
                      envelope * quad(common_phase + self.phase_shift_ch1_seq_mode_awg + dph))

            elif element == 5: # 'SECH/TANH'
                # mid_point for GAUSS and SINC and WURST and SECH/TANH
                # at = A*Sech[b*tp*2^(n - 1) ((t - tp/2)/tp)^n]
                # ph = 2*Pi*bw/b*Log[Cosh[b*(t - tp/2)]]/2/Tanh[b*tp/2]
                # SECH = at*sin(ph + phase_0)
                x_mean = int( length / 2 )

                f_start = pulse_frequency[index][0]
                f_end = pulse_frequency[index][1]
                # resonator-profile predistortion (measured or ideal RLC);
                # absolute mid-point, see the WURST branch
                c, ph_cor = self.awg_resonator_correction(length, pulse_start_smp[index] + x_mean,
                    pulse_start_smp[index], f_start, f_end, pulse_amp[index])
                #general.plot_1d( 'C', np.arange(0, length ), np.atleast_1d(c) )

                b = pulse_b_sech[index]
                n = pulse_n_wurst[index]
                bw = (pulse_frequency[index][1] - pulse_frequency[index][0]) / self.sample_rate_awg

                xs = np.arange(length)
                dx = xs - x_mean

                env_arg = (b * x_mean * 2**(n - 1)) * (np.abs(dx) / length)**n
                envelope = (1.0 / np.cosh(env_arg)) * c

                norm_factor = 2 * np.tanh(b * x_mean)
                phase_arg = (bw / b) * np.log(np.cosh(b * dx)) / norm_factor
                # carrier offset: centre the sweep on (f_start+f_end)/2 like WURST
                center_freq = (pulse_frequency[index][0] + pulse_frequency[index][1]) / 2
                phase_carrier = 2 * np.pi * center_freq / self.sample_rate_awg * xs
                total_phase = 2 * np.pi * phase_arg + phase_carrier + pulse_phase_np[index] + ph_cor

                # instantaneous frequency of the chirp (ph_cor not included)
                dph, s0, s1 = self._iq_cal_awg(center_freq + (f_end - f_start) * np.tanh(b * dx) / norm_factor)
                y1 = (norm_c * self.amplitude_0_awg * s0 / pulse_amp[index]) * envelope * quad(total_phase)
                y2 = (norm_c * self.amplitude_1_awg * s1 / pulse_amp[index]) * envelope * quad(total_phase + self.phase_shift_ch1_seq_mode_awg + dph)

            # shaped pulses (SINE..SECH/TANH) write through the common tail;
            # BLANK leaves y1 as None (zeros are already in the buffer)
            if y1 is not None:
                y1 = np.round(y1).astype(np.complex64)
                y2 = np.round(y2).astype(np.complex64)
                channel_1[current_pos + k_pad : current_pos + k_pad + length] = y1
                channel_2[current_pos + k_pad : current_pos + k_pad + length] = y2
                if key is not None:
                    if len(self.waveform_cache_awg) > 1024:
                        self.waveform_cache_awg.clear()
                    self.waveform_cache_awg[key] = ( y1, y2 )

            current_pos += segment

        # overlap merging always runs on the freshly assembled buffer with the
        # current TRIGGER_AWG intervals, whether the waveforms came from the
        # cache or were just computed
        if self.overlap_flag == True:

            chmod1, chmod2 = self.post_process_overlap(channel_1, channel_2, tr_awg_array)
            self.dac_window = int( len(chmod1) / 4 )
            #xs = ( round( 1000 / self.sample_rate_awg, 1 ) ) * np.arange(len(chmod1))
            #general.plot_1d_test('DAC bufferOVER', xs, (chmod1, chmod2), label = 'ch')

            return chmod1, chmod2

        else:
            self.dac_window = int( len(channel_1) / 4 )

            #xs = ( round( 1000 / self.sample_rate_awg, 1 ) ) * np.arange(len(channel_1))
            #general.plot_1d_test('DAC buffer', xs, (channel_1, channel_2), label = 'ch')

            return channel_1, channel_2

    def post_process_overlap(self, channel_1, channel_2, intervals):
        if len(intervals) == 0:
            return channel_1, channel_2

        intervals = intervals[intervals[:, 1].argsort()]
        starts = intervals[:, 1]
        ends = intervals[:, 2]

        has_gap = starts[1:] > ends[:-1]
        start_indices = np.append([True], has_gap)
        end_indices = np.append(has_gap, [True])

        final_starts = starts[start_indices]
        cumulative_max_ends = np.maximum.accumulate(ends)
        final_ends = cumulative_max_ends[end_indices]
        
        merged_lengths = final_ends - final_starts
        total_samples = np.sum(merged_lengths)

        master_1 = np.zeros(total_samples, dtype=np.complex64)
        master_2 = np.zeros(total_samples, dtype=np.complex64)

        current_src_pos = 0
        for row in intervals:
            start_dst = int(row[1])
            end_dst = int(row[2])
            length = end_dst - start_dst

            chunk_1 = channel_1[current_src_pos : current_src_pos + length]
            chunk_2 = channel_2[current_src_pos : current_src_pos + length]

            group_idx = np.searchsorted(final_starts, start_dst, side='right') - 1
            
            offset_in_group = start_dst - final_starts[group_idx]
            group_global_start = np.sum(merged_lengths[:group_idx]) if group_idx > 0 else 0
            
            dst_pos = group_global_start + offset_in_group

            master_1[dst_pos : dst_pos + length] += chunk_1
            master_2[dst_pos : dst_pos + length] += chunk_2

            current_src_pos += length

        clip = lambda m: (np.clip(np.round(m.real), -32767, 32767) + 1j * np.clip(np.round(m.imag), -32767, 32767)).astype(np.complex64)
        final_1 = clip(master_1)
        final_2 = clip(master_2)

        return final_1, final_2

    def double_gauss(self, x, bl, a1, x1, w1, a2, x2, w2):
        return bl + a1 * np.exp( -(x - x1)**2 / w1  ) + a2 * np.exp( -(x - x2)**2 / w2  )

    def triple_gauss(self, x, bl, a1, x1, w1, a2, x2, w2, a3, x3, w3):
        return bl + a1 * np.exp( -(x - x1)**2 / w1  ) + a2 * np.exp( -(x - x2)**2 / w2  ) + a3 * np.exp( -(x - x3)**2 / w3  )

    def triple_lorentzian(self, x, bl, a1, x1, w1, a2, x2, w2, a3, x3, w3):
        return bl + a1 * 0.5 * w1 / np.pi / ( (x - x1)**2 + (0.5 * w1)**2  ) + a2 * 0.5 * w2 / np.pi / ( (x - x2)**2 + (0.5 * w2)**2  ) + a3 * 0.5 * w3 / np.pi / ( (x - x3)**2 + (0.5 * w3)**2  )

    def round_to_closest_awg(self, x, y):
        """
        A function to round x to divisible by y
        """
        return round(( y * ( ( x // y ) + (round(x % y, 2) > 0) ) ), 1)

    ####################BOARD#######################
    def write_data_GIM_brd(self):
        if self.test_flag != 'test':
            size , data             = self.data_buf_IP_GIM_brd
            len_2st_ch              = self.adc_window
            # detection sub-tick residual bookkeeping: pack id == data row.
            # Only nonzero residues are recorded, so a coarse (3.2 ns) run
            # leaves the dict empty and the readout keeps its no-op fast path.
            _det_res = self._det_residue_samples()
            if _det_res:
                self.det_residual_by_nid[int(self.nIP_No_brd)] = _det_res

            setSwitchEn_GIMRet      = self.setSwitchEn_GIM     (0                                                )
            
            rstFIFO_GIMRet          = self.rstFIFO_GIM         ((self.nIP_No_brd&1)                              )
            setWriteEnable_GIMRet   = self.setWriteEnable_GIM  ((self.nIP_No_brd&1), 1                           ) 

            setFIFOCnt_GIMRet       = self.setFIFOCnt_GIM      ((self.nIP_No_brd&1), self.gimSum_brd             ) 
            writeIPRet              = self.writeIP             (data               , ctypes.c_int32(size)        )
            set1stChanImpLen_GIMRet = self.set1stChanImpLen_GIM((self.nIP_No_brd&1), ctypes.c_int32(len_2st_ch)  )   
            
            setWriteEnable_GIMRet   = self.setWriteEnable_GIM  ((self.nIP_No_brd&1), 0                           )
            setId_GIMRet            = self.setId_GIM           ((self.nIP_No_brd&1), self.nIP_No_brd     ,     0 )
            setGIM_modeRet          = self.setGIM_mode         ((self.nIP_No_brd&1), ((self.nIP_No_brd - 1)&1), self.flag_sum_brd)
            
            setSelect_GIMRet        = self.setSelect_GIM       ((self.nIP_No_brd&1)                              )
            setSwitchEn_GIMRet      = self.setSwitchEn_GIM     (1                                                )


        elif self.test_flag == 'test':
            size , data             = self.data_buf_IP_GIM_brd
            len_2st_ch              = self.adc_window
            # detection sub-tick residual bookkeeping: pack id == data row.
            # Only nonzero residues are recorded, so a coarse (3.2 ns) run
            # leaves the dict empty and the readout keeps its no-op fast path.
            _det_res = self._det_residue_samples()
            if _det_res:
                self.det_residual_by_nid[int(self.nIP_No_brd)] = _det_res

    def start_brd(self):
        if self.test_flag != 'test':
            self.setDACEnable_GIM(1)
            self.DAC_Start()
            self.setEnable_GIM(1)
            self.AdcStreamStart()

        elif self.test_flag == 'test':
            pass

    def write_data_DAC(self, nFIFO):
        """
        """
        if self.test_flag != 'test':
            len_1st_ch              = self.dac_window
            fl1  = np.array([-self.channel_1.real, -self.channel_1.imag, self.channel_2.real, self.channel_2.imag], dtype = ctypes.c_int16).T.ravel()
            self.arr1 = ( ctypes.c_int16 * len(fl1) )(*fl1)

            #writing data to FPGA
            self.rstDACFIFO_GIM( (nFIFO&1) )
            self.setDACWriteEnable_GIM( (nFIFO&1), 1 )
            retval = self.write_DAC_data( self.arr1, ctypes.c_int(len(self.arr1)) )
            self.setDACWriteEnable_GIM( (nFIFO&1), 0 )

        elif self.test_flag == 'test':
            len_1st_ch              = self.dac_window
            #general.message(len_1st_ch)
            #general.message(f'BUF: {int( len(self.channel_1) / 4 )}')

            assert( int( len(self.channel_1) / 4 ) == len_1st_ch ), 'Length of TRIGGER_AWG pulses does not equal to Length of AWG pulses'

    def _rewrite_ini(self, file_ini, transform):
        """Replace a complete INI atomically, preserving the original on failure."""
        file_path = os.path.join(lconf.ROOT_DIR, 'libs', file_ini)
        with open(file_path, encoding='utf-8', newline='') as stream:
            original = stream.read()
        if not original.strip():
            raise ValueError(f'Empty Insys configuration: {file_path}')
        updated = transform(original)
        if not updated.strip():
            raise ValueError(f'Refusing to empty Insys configuration: {file_path}')
        if updated == original:
            return
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='',
                                             dir=os.path.dirname(file_path), prefix=file_ini + '.',
                                             suffix='.tmp', delete=False) as stream:
                temporary = stream.name
                stream.write(updated)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, os.stat(file_path).st_mode & 0o7777)
            os.replace(temporary, file_path)
        finally:
            if temporary is not None and os.path.exists(temporary):
                os.unlink(temporary)

    def change_ini_file(self, search_text, new_text):
        """Replace text in exam_adc.ini, except in test mode."""
        self.change_two_ini_files('exam_adc.ini', search_text, new_text)

    def change_two_ini_files(self, file_ini, search_text, new_text):
        """Replace text in one INI, preserving the original if writing fails."""
        if self.test_flag == 'test':
            return
        self._rewrite_ini(file_ini, lambda text: text.replace(search_text, new_text))

    def change_three_ini_files(self, file_ini, search_text, new_text):
        """Set an active INI key, including in test mode, preserving comments."""
        key = re.escape(search_text.partition('=')[0].strip())
        pattern = rf'^([ \t]*{key}[ \t]*=[ \t]*)[^\s;]+'
        self._rewrite_ini(file_ini, lambda text: re.sub(
            pattern, lambda match: match[1] + new_text, text, flags=re.MULTILINE))

    def count_ip(self, ph):
        return np.sum( self.count_nip.reshape( len( self.count_nip ) // ph, ph, order = 'C' ), axis = 1 )
    
    def number_adc_window_in_buffer(self):
        return int( self.nStrmBufSizeb_brd / ( self.adc_window * 64 + 32 ) )

    def digitizer_iq(self, *args, **kwargs):
        # Deprecated alias for digitizer_demodulate (renamed 2026-07); kept
        # so existing user scripts keep working.
        return self.digitizer_demodulate(*args, **kwargs)

    def digitizer_demodulate(self, arr_i, arr_q, freq, ph = None, ph1 = None, ph2 = None, integral = False):

        # fall back to the phase corrections read from digitizer_insys.param by
        # digitizer_read_settings() (worker units: rad, rad/s, rad/s^2) whenever a
        # term is not passed explicitly; default 0.0 if read_settings was not run
        if ph is None:
            ph = getattr(self, 'zero_order', 0.0)
        if ph1 is None:
            ph1 = getattr(self, 'first_order', 0.0)
        if ph2 is None:
            ph2 = getattr(self, 'second_order', 0.0)

        if np.isnan(arr_i).any() or np.isnan(arr_q).any():
            return arr_i, arr_q

        #phi_rad = np.radians(ph)

        signal = arr_i + 1j * arr_q
        b = complex(self._rx_cal_b(freq))
        if b != 0 and self.detection_phase_list:
            b *= np.mean([-1.0 if str(l)[-1] in 'yi' else 1.0 for l in self.detection_phase_list])
        if b != 0:
            signal = (signal - b * np.conj(signal)) / (1.0 - abs(b) ** 2)
        timeaxis = signal.shape[0]
        
        fs = 2.5e9 / self.dec_coef
        t = np.arange(timeaxis) / fs
        # direct IF sampling: the AWG frequency -freq is demodulated at demod_offset - freq; a negative demod_offset turns the other way
        d = self.demod_offset_adc
        f_offset = (d - freq if d > 0 else d + freq if d < 0 else freq) * 1e6

        if (ph1 != 0.0) or (ph2 != 0.0):
            correction = np.exp(-1j * (2 * np.pi * f_offset * t + ph + ph1 * t + ph2 * t**2) )
        else:
            correction = np.exp(-1j * (2 * np.pi * f_offset * t + ph) )

        new_shape = (timeaxis,) + (1,) * (signal.ndim - 1)
        corrected_signal = signal * correction.reshape(new_shape)

        if not integral:
            return corrected_signal.real, corrected_signal.imag
        elif (integral) and len(signal.shape) == 2:

            scale = 0.4 * self.dec_coef
            window = corrected_signal[self.win_left : self.win_right, :]

            res_i = np.sum(window.real, axis=0) * scale
            res_q = np.sum(window.imag, axis=0) * scale

            return res_i, res_q

        else:
            raise ValueError("Incorrect dimension of the array")

    def digitizer_expand_phase_cycling(self, p_input, *pulse_args):
        phases = ['+x', '+y', '-x', '-y']
        norm = {'x':0, 'y':1, '-x':2, '-y':3, '+':0, '-':2, 'i':1, '-i':3, '0':0}

        def parse_to_indices(s):
            if not s: return [0]
            if isinstance(s, list):
                return [phases.index(p.strip()) if p.strip() in phases else norm.get(p.strip().lower().replace(' ', ''), 0) for p in s]
            
            s_clean = s.replace(' ', '')
            if ',' in s_clean:
                parts = [p for p in s_clean.split(',') if p]
                return [phases.index(p) if p in phases else norm.get(p.lower(), 0) for p in parts]
               
            def get_recursive(st):
                st = st.replace('D', '').lower().replace(' ', '')
                if not st: return [0]
                if '[' not in st and '(' not in st:
                    return [norm.get(st.strip(), 0)]
                is_quad = st.startswith('[')
                inner = get_recursive(st[1:-1])
                steps, shift = (4, 1) if is_quad else (2, 2)
                return [(p_idx + step * shift) % 4 for step in range(steps) for p_idx in inner]
            
            return get_recursive(s_clean)

        raw_sequences = [parse_to_indices(arg) for arg in pulse_args]
        
        target_len = 1
        for i, seq in enumerate(raw_sequences):
            arg = pulse_args[i]
            if isinstance(arg, str) and ('(' in arg or '[' in arg):
                if len(seq) > 1: target_len *= len(seq)
        
        if target_len == 1:
            for seq in raw_sequences:
                if len(seq) > 1:
                    target_len = abs(target_len * len(seq)) // math.gcd(target_len, len(seq))
        
        if target_len < 2: target_len = 2

        pulses_final = []
        current_repeat = 1
        for i, seq in enumerate(raw_sequences):
            arg = pulse_args[i]
            if isinstance(arg, str) and ('(' in arg or '[' in arg):
                expanded = [p for p in seq for _ in range(current_repeat)]
                final = (expanded * (target_len // len(expanded) + 1))[:target_len]
                current_repeat *= len(seq)
            else:
                final = (seq * (target_len // len(seq) + 1))[:target_len]
            pulses_final.append(final)


        if isinstance(p_input, (list, str)) and not any(ph in str(p_input).lower() for ph in ['x','y']):
            if isinstance(p_input, str):
                coeffs = [float(x) for x in re.findall(r'-?\d+\.?\d*', p_input)]
            else:
                coeffs = p_input
                
            receiver_indices = []
            for step in range(target_len):
                rec_sum = sum(coeffs[i] * pulses_final[i][step] 
                              for i in range(min(len(coeffs), len(pulses_final))))
                receiver_indices.append(int(round(rec_sum)) % 4)
        else:
            det_indices = parse_to_indices(p_input)
            receiver_indices = (det_indices * (target_len // len(det_indices) + 1))[:target_len]

        to_str = lambda indices: [phases[i] for i in indices]
        return {"pulses": [to_str(p) for p in pulses_final], "receiver": to_str(receiver_indices)}

def main():
    pass

if __name__ == "__main__":
    main()
