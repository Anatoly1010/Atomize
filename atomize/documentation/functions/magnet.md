# Magnetic Field Controllers

Bruker BH15 module was rewritten from the [FSC2 module](http://users.physik.fu-berlin.de/~jtt/fsc2/fsc2.html) originally created by Jens Thomas Törring in C. Communication with Bruker ER032M field controller can be achieved using the same module.

## Devices

| Device                                                                                          | Tested  | Connection                                  |
| ----------------------------------------------------------------------------------------------- | ------- | ------------------------------------------- |
| **Bruker BH15**                                                                                 | 01/2021 | GPIB (linux-gpib)                           |
| **Bruker ER032M**                                                                               | —       | GPIB (linux-gpib); available via BH15 module |
| **Bruker ER031M**                                                                               | 01/2021 | RS-232 (Arduino-emulated keyboard)          |
| **[Homemade ITC1](https://patents.google.com/patent/RU2799103C1/en?oq=RU2799103C1)**            | 04/2023 | RS-232                                      |
| **Bruker field controllers via Xepr API**                                                       | 11/2026 | SSH to the Xepr PC                          |

!!! note
    The Xepr API module (`Bruker_Xepr`) sets the field through a running Xepr program on the spectrometer PC. Xepr must have **Processing → XeprAPI → Enable Xepr API** switched on, and the PC must accept an SSH key login; nothing else is installed there. The module keeps one SSH session open for the whole script and sets the field through a CW experiment of its own, created on first use (`experiment` in the config file).

!!! note
    The highest field of the ITC1 field controller is given by the `max_field` parameter of the config file, 9000 G by default. It should match the limit of the controller.

## Functions

### magnet_name() { #magnet_name data-toc-label="magnet_name" }

```python
magnet_name()    # -> str; device name
```

This function returns device name.

---

### magnet_setup(start_field, step_field) { #magnet_setup data-toc-label="magnet_setup" }

```python
magnet_setup(3500, 10)    # start field 3500 G, step 10 G (for sweeps)
```

This function is used to set the start field and the field step used in sweeps. The function expects two floating point arguments both in Gauss.

As it is indicated [here:](http://users.physik.fu-berlin.de/~jtt/fsc2/Magnet-Functions.html#magnet_005fsweep_005fup_0028_0029) for Bruker BH15 field controller for some combinations of the start field and field step size deviations between the requested field and the real field may result of up to 25 mG. If the maximum field deviation was larger than 5 mG at the end of the test run as well as the experiment the maximum field deviation is printed out. To minimize these deviations use a start field that is a multiple of 50 mG and avoid sweeps with more than about 2000 steps away from the start field.

!!! note
    The function is available for ITC1 field controller but has no meaning.

---

### magnet_field(*field) { #magnet_field data-toc-label="magnet_field" }

```python
magnet_field()        # -> float (query)
magnet_field(1000)    # set magnetic field to 1000 G
```

This function queries or sets the magnetic field in Gauss. If an argument is specified the function sets a new magnetic field value. If there is no argument the function returns the current magnetic field. For the Bruker BH15 and Bruker ER031M field controllers this function returns the current field setting in Gauss.

For Bruker BH15 field controller setting a field with this function while also having initialized the magnet using [`magnet_setup()`](#magnet_setup) may result in deviations between the requested field and the real field of up to 25 mG.

Requesting the current value of the field is only possible, if the function [`magnet_setup()`](#magnet_setup) has been called or a field already has been set.

For the Xepr API module the query returns the field reported by the Xepr field controller, or `None` before the module has set a field. Setting the field returns as soon as Xepr accepts the value and does not wait for the magnet to settle; use the `field_wait` parameter of the config file or [`general.wait()`](general_functions/general_functions.md#wait-for-the-specified-amount-of-time) before measuring.

---

### magnet_sweep_up() { #magnet_sweep_up data-toc-label="magnet_sweep_up" }

```python
magnet_sweep_up()    # -> float; sweep up by the step from magnet_setup()
```

This function does not take an argument and starts sweeping of magentic field up using the field step value specified in [`magnet_setup()`](#magnet_setup) function. It can be used only if the function [`magnet_setup()`](#magnet_setup) has been called before. The function returns the new field value.

!!! note
    The function is not available for Bruker ER031M and ITC1 field controllers.

---

### magnet_sweep_down() { #magnet_sweep_down data-toc-label="magnet_sweep_down" }

```python
magnet_sweep_down()    # -> float; sweep down by the step from magnet_setup()
```

This function does not take an argument and starts sweeping of magentic field down using the field step value specified in [`magnet_setup()`](#magnet_setup) function. It can be used only if the function [`magnet_setup()`](#magnet_setup) has been called before. The function returns the new field value.

!!! note
    The function is not available for Bruker ER031M and ITC1 field controllers.

---

### magnet_reset_field() { #magnet_reset_field data-toc-label="magnet_reset_field" }

```python
magnet_reset_field()    # -> float; reset to start field from magnet_setup()
```

This function resets the magnetic field to the start field value specified in a previous call of [`magnet_setup()`](#magnet_setup). The function returns the new field value.

!!! note
    The function is not available for Bruker ER031M and ITC1 field controllers.

---

### magnet_field_step_size(*step) { #magnet_field_step_size data-toc-label="magnet_field_step_size" }

```python
magnet_field_step_size()      # -> float; minimum field step size in G
magnet_field_step_size(10)    # -> float; nearest possible step to 10 G
```

This function returns the minimum field step size (in Gauss) if called without an argument and the possible field step size (in Gauss) nearest to the argument.

!!! note
    The function is not available for Bruker ER031M, ITC1 and Xepr API field controllers.

---

### magnet_fast() { #magnet_fast data-toc-label="magnet_fast" }

```python
magnet_fast()    # switch to the fast settling mode
```

This function switches the field controller to the fast settling mode, in which a new field value is reached in about 4 s. The function does not take an argument.

The PID parameters depend on the magnet. They are given by the `pid_fast` and `pid_accurate` lines in the `[SPECIFIC]` section of the config file, in the order `kp` in Gauss, `ki` in s, `kd` in s, and the period in ms. Without these lines `pid_fast = 100, 0.15, 0.08, 2` and `pid_accurate = 1000, 0.6, 0.08, 10` are used. Use [`magnet_autotune()`](#magnet_autotune) to find the values.

!!! note
    The function is available only for the ITC1 field controller.

---

### magnet_accurate() { #magnet_accurate data-toc-label="magnet_accurate" }

```python
magnet_accurate()    # switch to the accurate settling mode
```

This function switches the field controller to the accurate settling mode, in which a new field value is reached in about 8-10 s. The mode is slower than the one set by [`magnet_fast()`](#magnet_fast), but the residual field deviation is smaller. The function does not take an argument. The PID parameters are given by the `pid_accurate` line of the config file, see [`magnet_fast()`](#magnet_fast).

!!! note
    The function is available only for the ITC1 field controller.

---

### magnet_status() { #magnet_status data-toc-label="magnet_status" }

```python
magnet_status()             # -> dict; state of the controller
magnet_status()['field']    # -> float; measured magnetic field in G
```

This function returns the state of the field controller as a dictionary, or `None` if the controller does not answer. The main keys are: `field` and `set` are the measured and the set magnetic field in Gauss; `pwm` and `dac` are the outputs in %; `temp` is the temperature of the Hall probe, `nan` if its sensor is broken; `max` is the highest field in Gauss allowed by the controller; `fault` is 1 if the magnetic field does not follow the output.

!!! warning
    If the output is almost full but the magnetic field does not change for about 10 s, the controller switches the output off and sets `fault` to 1. This happens if the field is set while the magnet power supply is off, or if the signal of the Hall probe is lost. A new field value set with `magnet_field()` clears `fault` and switches the output on again. During a field sweep every point does this, so check that the power supply is on and the Hall probe is connected before the experiment.

!!! note
    The function is available only for the ITC1 field controller with the firmware from 12/2026 or newer.

---

### magnet_autotune(amplitude, window, accept) { #magnet_autotune data-toc-label="magnet_autotune" }

```python
magnet_autotune(amplitude = 3, window = 200, accept = False)    # -> dict; find the PID parameters
magnet_autotune(accept = True)                                  # find and use the PID parameters
```

This function finds the PID parameters for the magnet at the present magnetic field. Set the field and wait until it is stable before calling the function. The controller changes its output by `amplitude` (from 0.1 to 20 %) up and down, so the field oscillates; the procedure stops if the field deviates by more than `window` (from 1 to 600 G). It takes from 20 s to several minutes, and the script waits for the end.

The function returns a dictionary with the parameters `kp` and `ki`, the overshoot in % for a small field step (`overshoot`), and the field noise in Gauss (`noise`), or `None` if the procedure is refused or fails. The previous parameters stay in use unless `accept = True`. The new ones are lost when the controller is switched off or when [`magnet_fast()`](#magnet_fast) or [`magnet_accurate()`](#magnet_accurate) is called.

!!! note
    The function is available only for the ITC1 field controller with the firmware from 12/2026 or newer.

---

### magnet_command(command) { #magnet_command data-toc-label="magnet_command" }

```python
magnet_command(command)    # str -> none
```

This function for sending an arbitrary command to the device in a string format. No output is expected.

!!! note
    The function is not available for Bruker ER031M, ITC1 and Xepr API field controllers.
