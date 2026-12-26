# Plotting Functions

## General information

Plotting of raw experimental data is available via [Liveplot](https://github.com/PhilReinhold/liveplot) library modified according to the aims of the project. The general idea of the Liveplot is a possibility to see your data as it comes in to your script, with minimal effort using an appropriate shell to cover verbose syntax.

The [Liveplot](https://github.com/PhilReinhold/liveplot) provides several possibilities for plotting 1D and 2D data. For raw experimental data plotting mainly four of them are applicable. An additional customizability has been added to these functions in comparison with the original Liveplot library. The functions are the following:

| Function | Description |
| -------- | ----------- |
| [`plot_1d(*args, **kargs)`](usage.md#1d-plotting)             | 1D plot |
| [`plot_1d_test(*args, **kargs)`](usage.md#1d-plotting-in-the-test-run)             | 1D plot in the test run |
| [`plot_2d(*args, **kargs)`](usage.md#2d-plotting)             | 2D plot |
| [`plot_2d_test(*args, **kargs)`](usage.md#2d-plotting-in-the-test-run)             | 2D plot in the test run |
| [`update_2d(*args, **kargs)`](usage.md#2d-partial-updates)    | Partial (column-range) update of a 2D plot |
| [`text_label('label', DynamicValue)`](usage.md#dynamic-labeling) | Dynamic plot label |
| [`plot_remove('name_of_plot')`](usage.md#clearing)            | Clear a plot |

## GUI features

### Current Plots dock

Right-click in the Current Plots dock area to access:

| Action | Result |
| ------ | ------ |
| Delete dock         | Remove the selected dock with graphs |
| Open 1D CSV         | Open multi-column CSV data and plot it in a new graph dock |
| Open 2D CSV         | Open 2D CSV data and plot it in a new graph dock |

### Graph docks — mouse / keyboard

Click a curve, or its name in the legend, to make it **active**: it goes on top and its name is highlighted. `Alt` and `Ctrl` + drag then act on the active curve from anywhere in the plot. With no active curve, they act on the curve under the cursor, which becomes active. Click the highlighted name to have no active curve again.

The **Move**, **Scale** and **Ruler** buttons in the plot header do the same without the keys: while one is pressed, a plain left-drag moves or scales the active curve (the nearest one if none is active) or draws the ruler. Press the button again to return to zooming; switching **Ruler** off also removes the ruler. In a narrow plot the buttons are shortened to **M**, **S** and **R**. 2D plots have only **Ruler**. The **?** button lists all mouse actions.

The **Normalize** button (**N** in a narrow plot) scales and shifts the shown curves for comparison. It changes only the display: the data and the saved files keep the original values. With an active curve, every other curve is matched to it by a fit that allows for noise in both curves; curves of a different shape, or of the opposite sign, get the same height instead. With no active curve, or when nothing else is shown, the lowest level of each curve goes to 0 and the highest to 1; noise and single spikes do not decide these levels. Only the shown X range is used, so zoom in to choose the region. On a logarithmic Y axis the curves are only scaled, not shifted.

Two curves drawn together, such as I and Q of one experiment or two curves of one file, are a pair and get the same scale. It is found from the curve with the larger signal; the other one is not shifted, so a nearly zero Q stays nearly zero. If the two curves are not I and Q, for example two temperatures, choose **Unpair** in the curve menu: each curve then gets its own scale at the next press of **Normalize**, also with new live data, until the plot is cleared. Curves drawn by separate `plot_1d()` calls are never paired. The scale is shown after the curve name, for example `ch ×0.0143`, and the numbers on the Y axis no longer apply to that curve. The scale stays fixed when new data arrive; press the button again to update it. Switching FFT, derivative or the logarithmic Y axis resets it.

| Action | Result |
| ------ | ------ |
| Middle-click curve name in legend  | Remove the curve from the graph |
| Left-click a curve or its name     | Make the curve active and bring it to the top layer |
| Left-click the line in the legend  | Hide / show the curve |
| Right-click curve name in legend   | Menu: Bring to front, Normalize to 0…1, Unpair (only for a pair), Reset shift and scale, Hide, Delete |
| `Alt` + drag                       | Shift the active curve vertically or horizontally |
| `Ctrl` + drag                      | Scale the active curve vertically |
| `Alt` + Left-click a curve         | Reset its shift and scale to original values; for an I/Q pair, both curves |
| Double-click                       | Show/hide cross-hair (1D) or cross-section (2D) widget |
| Middle-click                       | Lock the cross-hair or cross-section widget in its current position |
| `Shift` + left-drag                | Ruler — measure distance between two points (snapped) |
| `Shift` + `Ctrl` + left-drag       | Ruler with free coordinates (no snapping) |
| `Shift` (press again)              | Hide the current ruler |

**Ruler details:** For 1D plots the endpoints snap to the nearest data point of the curve under the press position, and the ruler adopts that curve's color; the label shows ΔX, ΔY, and the (X, Y) of both endpoints. For 2D plots the endpoints snap to the nearest pixel center, and the label shows ΔX, ΔY, ΔZ, and the (X, Y, Z) of both endpoints. The ruler stays on screen independently of the cross-hair / cross-section widget: toggling that widget off leaves the ruler in place. To remove it, press `Shift` once more (without dragging) or use *Clear Ruler*. It is dropped automatically only when the axes are transformed (FFT / log / derivative) or a new dataset is plotted.

### Graph dock right-click menu

| Action | Result |
| ------ | ------ |
| Import Data  | Open 1D data in multi-column CSV format and plot it directly in the graph dock |
| Export Data  | Save 2D data from the displayed contour plot |
| Hide Label   | Toggle the visibility of labels on the cross-hair or cross-section widgets |
| Clear Ruler  | Remove the current ruler overlay from the 1D or 2D plot |
