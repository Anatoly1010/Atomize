#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import gc
import sys
import pyvisa
import numpy as np
from pyvisa.constants import StopBits, Parity, BufferOperation
import atomize.main.local_config as lconf
import atomize.device_modules.config.config_utils as cutil
import atomize.general_modules.general_functions as general
try:
    import atomize.control_center.field_param as field_param
except ImportError:
    field_param = None

class ITC_FC:
    #### Basic interaction functions
    def __init__(self):

        #### Inizialization
        # setting path to *.ini file
        self.path_current_directory_local = lconf.load_config_device()
        self.path_config_file = os.path.join(self.path_current_directory_local, 'ITC_FC_config.ini')
        self.path_calib_file = os.path.join(self.path_current_directory_local, 'Calibration_curve_08_2024_Sibir_magnet.csv')
        self._cs = None


        # configuration data
        self.config = cutil.read_conf_util(self.path_config_file)
        self.specific_parameters = cutil.read_specific_parameters(self.path_config_file)

        # Ramges and limits
        self.min_field = -50
        # the same limit is built into the controller: 9000 G for SN1 and SN3, 15000 G for SN2
        self.max_field = int(self.specific_parameters.get('max_field', 9000))
        # p, i, d, tpid of magnet_fast() and magnet_accurate(); they depend on the magnet
        self.pid_fast = self._read_pid('pid_fast', '100, 0.15, 0.08, 2')
        self.pid_accurate = self._read_pid('pid_accurate', '1000, 0.6, 0.08, 10')

        # Test run parameters
        # These values are returned by the modules in the test run 
        if len(sys.argv) > 1:
            self.test_flag = sys.argv[1]
        else:
            self.test_flag = 'None'

        if self.test_flag != 'test':
            if self.config['interface'] == 'rs232':
                try:
                    self.status_flag = 1
                    rm = pyvisa.ResourceManager()
                    self.device = rm.open_resource(self.config['serial_address'],
                    write_termination=self.config['write_termination'], read_termination='\r\n', baud_rate=self.config['baudrate'],
                    data_bits=self.config['databits'], parity=self.config['parity'], stop_bits=self.config['stopbits'])
                    self.device.timeout = self.config['timeout'] # in ms

                    self.field = 0.
                    self.field_step = 0.

                    try:
                        # test should be here
                        self.status_flag = 1
                    except (pyvisa.VisaIOError, BrokenPipeError):
                        self.status_flag = 0
                        general.message(f"No connection {self.__class__.__name__}")
                        sys.exit()
                except (pyvisa.VisaIOError, BrokenPipeError):
                        general.message(f"No connection {self.__class__.__name__}")
                        sys.exit()

        elif self.test_flag == 'test':
            self.test_field = 3500

    def _read_pid(self, name, default):
        values = [float(value) for value in self.specific_parameters.get(name, default).split(',')]
        if len(values) != 4:
            raise ValueError(f'{name} in {self.path_config_file} should have four values: p, i, d, tpid')
        return values

    @property
    def cs(self):
        """
        Calibration curve of the magnet, built on first use. Only magnet_field()
        with calibration = 'True' evaluates it, while scipy.interpolate costs
        0.25 s of start up for every script that opens the field controller.
        The curve is optional: only a setup whose magnet was measured has the file.
        """
        if self._cs is None:
            if not os.path.isfile(self.path_calib_file):
                raise FileNotFoundError(f'No calibration curve for this magnet: {self.path_calib_file}')
            from scipy.interpolate import CubicSpline
            temp = np.genfromtxt(self.path_calib_file, dtype = float, delimiter = ',',
                                 skip_header = 1, comments = '#')
            calibration_data = np.transpose(temp)
            self._cs = CubicSpline(calibration_data[0],
                                   calibration_data[1] / calibration_data[0] / 0.999826,
                                   bc_type = 'natural')
        return self._cs

    def close_connection(self):
        if self.test_flag != 'test':
            self.status_flag = 0;
            gc.collect()
        elif self.test_flag == 'test':
            pass

    def device_write(self, command):
        if self.status_flag == 1:
            #general.wait('900 ms') # very important to have timeout here
            command = str(command)
            self.device.write(command)
        else:
            self.status_flag = 0
            general.message(f"No connection {self.__class__.__name__}")
            sys.exit()

    def device_query(self, command, start):
        """
        Send a question and return the answer line that begins with start, or None
        if there is none. The controller also answers OK or FAIL to every setting,
        and nobody reads these lines, so the ones still in the buffer are skipped.
        """
        if self.status_flag == 1:
            self.device.flush(BufferOperation.discard_read_buffer)
        self.device_write(command)
        try:
            while True:
                answer = self.device.read().strip()
                if answer.startswith(start):
                    return answer
        except pyvisa.VisaIOError:
            general.message(f'{self.__class__.__name__}: no answer to {command}; the controller may have an older firmware')
            return None

    #### device specific functions
    def magnet_name(self):
        if self.test_flag != 'test':
            answer = self.config['name']
            return answer
        elif self.test_flag == 'test':
            answer = self.config['name']
            return answer

    def magnet_setup(self, start_field, field_step):
        if self.test_flag != 'test':
            if start_field <= self.max_field and start_field >= self.min_field:
                self.field = start_field
                self.field_step = field_step
                self.magnet_field(self.field)

        elif self.test_flag == 'test':
            assert(start_field <= self.max_field and start_field >= self.min_field),\
                f'Incorrect field range. The available range is from {self.min_field} to {self.max_field}'
            self.field = start_field
            self.field_step = field_step
            self.magnet_field(self.field)

    def magnet_field(self, *field, calibration = 'False'):
        if self.test_flag != 'test':
            if len(field) == 1:
                
                    field = round( field[0], 3 )
                    if field <= self.max_field and field >= self.min_field:
                        if calibration == 'False':
                            self.device_write(f'CF {field} #13 #10')
                            self.field = field
                        elif calibration == 'True':
                            if field < 300:
                                self.device_write(f'CF {round(field / self.cs(301) , 3)} #13 #10')
                                self.field = round(field / self.cs(301), 3)
                            elif field > 7800:
                                self.device_write(f'CF {round(field / self.cs(7799) , 3)} #13 #10')
                                self.field = round(field / self.cs(7799), 3)
                            else:
                                self.device_write(f'CF {round(field / self.cs(field) , 3)} #13 #10')
                                self.field = round(field / self.cs(field), 3)
                                #general.message(self.field)
                            
                        # it takes a lot to process the command
                        #general.wait('70 ms')
                        self._write_field_status(self.field)
                        return self.field

            elif len(field) == 0:
                    answer = self.field
                    return answer

        elif self.test_flag == 'test':
            if len(field) == 1:
                field = field[0]
                assert(field <= self.max_field and field >= self.min_field),\
                    f'Incorrect field range. The available range is from {self.min_field} to {self.max_field}'
                if calibration == 'False':
                    self.field = field
                elif calibration == 'True':
                    if field < 300:
                        self.field = round(field / self.cs(301), 3)
                    elif field > 7800:
                        self.field = round(field / self.cs(7799), 3)
                    else:
                        self.field = round(field / self.cs(field), 3)
                return self.field
            elif len(field) == 0:
                answer = self.test_field
                return answer
            else:
                assert(1 == 2), 'Invalid argument; field: float'

    def _write_field_status(self, field):
        """Keep the field shown by the other windows up to date."""
        if field_param is None:
            return
        try:
            field_param.write_field(field)
        except OSError:
            pass

    ##### UNDOCUMENTED; FOR TEST ONLY
    def magnet_pid(self, p = 100, i = 0.15, d = 0.08, tpid = 2):
        """
        Set the PID parameters of the field controller.

        p    - field deviation in G above which the PWM is switched to the relay
               mode (0% or 100%);
        i    - integration time constant in s;
        d    - differentiation time constant in s;
        tpid - period of the PID iteration and averaging in ms (from 2 to 500).

        Two parameter sets are used if the config file has no pid_fast and pid_accurate:
        fast settling (~4 s):            p = 100, i = 0.15, d = 0.08, tpid = 2
        accurate but slow (~8-10 s):     p = 1000, i = 0.6, d = 0.08, tpid = 10
        """
        if self.test_flag != 'test':
            p_coef = round(p, 3)
            i_coef = round(i, 3)
            d_coef = round(d, 3)
            tpid_coef = round(tpid, 3)
            # without a pause the controller loses the beginning of the next command
            for command in (f'KP {p_coef}', f'KI {i_coef}', f'KD {d_coef}', f'TPID {tpid_coef}'):
                self.device_write(command)
                general.wait('20 ms')

        elif self.test_flag == 'test':
            assert(p >= 0), 'Incorrect KP value; the field deviation in G should be positive'
            assert(i >= 0), 'Incorrect KI value; the integration time constant in s should be positive'
            assert(d >= 0), 'Incorrect KD value; the differentiation time constant in s should be positive'
            #assert(tpid >= 2 and tpid <= 500), 'Incorrect TPID value. The available range is from 2 to 500 ms'

    def magnet_fast(self):
        """
        Switch the field controller to the fast settling mode (~4 s).
        """
        self.magnet_pid(*self.pid_fast)

    def magnet_accurate(self):
        """
        Switch the field controller to the accurate, but slow settling mode (~8-10 s).
        """
        self.magnet_pid(*self.pid_accurate)

    def magnet_pid_state(self, state):
        if self.test_flag != 'test':
            p = int(state)

            self.device_write(f'pid {p}')
        elif self.test_flag == 'test':
            p = int(state)
            assert(p == 0 or p == 1), 'Incorrect PID state; state: [0, 1]'

    def magnet_shim(self, level):
        if self.test_flag != 'test':
            p = int(level)
            self.device_write(f'pwm {p}')

        elif self.test_flag == 'test':
            p = int(level)
            assert(p <= 100 and p >= 0), 'Incorrect shim value. The available range is from 0 to 100'

    def magnet_status(self):
        """
        Ask the controller for its state: the measured and the set field (field, set, G),
        outputs (pwm, dac, %), probe temperature (temp, nan if the sensor is broken),
        fault (1 if the Hall signal is lost and the output is switched off) and other flags.

        Never ask with 'field?': the firmware before 12/2026 takes it for 'field 0'.
        """
        if self.test_flag != 'test':
            answer = self.device_query('status?', 'sn=')
            if answer is None:
                return None
            pairs = (item.split('=') for item in answer.split())
            return {key: int(value) if value.isdigit() else float(value) for key, value in pairs}

        elif self.test_flag == 'test':
            return {'sn': 1, 'max': self.max_field, 'field': self.test_field, 'set': self.test_field,
                    'quad': 0., 'pwm': 30., 'dac': 30., 'temp': 40., 'pid': 1, 'sweep': 0, 'tune': 0,
                    'fault': 0, 'wdreset': 0}

    def magnet_autotune(self, amplitude = 3, window = 200, accept = False):
        """
        Find the PID parameters at the present field; takes from 20 s to several minutes.

        amplitude - change of the output in % (from 0.1 to 20);
        window    - largest allowed field deviation in G (from 1 to 600);
        accept    - use the new parameters; they are lost when the controller is switched off.

        Returns a dictionary with kp, ki, overshoot (%) and noise (G), or None.
        """
        if self.test_flag != 'test':
            self.device_write(f'autotune {amplitude} {window}')
            general.wait('20 ms')
            answer = self.device_query('tune?', 'TUNE')
            if answer is not None and not answer.startswith('TUNE running'):
                general.message(f'{self.__class__.__name__}: the autotune is refused; it needs a stable field, PID on and no fault')
                return None
            while answer is not None and answer.startswith('TUNE running'):
                general.wait('2 s')
                answer = self.device_query('tune?', 'TUNE')
            if answer is None:
                return None
            if not answer.startswith('TUNE done'):
                general.message(f'{self.__class__.__name__}: {answer}')
                return None
            if accept:
                # the controller refuses tuneok for a moment after the end of the autotune
                general.wait('1 s')
                self.device_write('tuneok')
            pairs = (item.split('=') for item in answer.split()[2:])
            return {key.rstrip('%'): float(value) for key, value in pairs}

        elif self.test_flag == 'test':
            assert(amplitude >= 0.1 and amplitude <= 20), 'Incorrect amplitude. The available range is from 0.1 to 20 %'
            assert(window >= 1 and window <= 600), 'Incorrect window. The available range is from 1 to 600 G'
            return {'kp': 1000., 'ki': 1., 'overshoot': 10., 'noise': 0.01}

    def magnet_command(self, command):
        if self.test_flag != 'test':
            command = str(command)
            self.device_write(command)
            # field_controller_write(command+'\r')

        elif self.test_flag == 'test':
            pass

def main():
    pass

if __name__ == "__main__":
    main()