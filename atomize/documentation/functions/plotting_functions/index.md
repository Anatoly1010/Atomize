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

| Action | Result |
| ------ | ------ |
| Middle-click curve name in legend  | Remove the curve from the graph |
| Left-click a curve or its name     | Make the curve active and bring it to the top layer |
| Left-click the line in the legend  | Hide / show the curve |
| Right-click curve name in legend   | Menu: Bring to front, Reset shift and scale, Hide, Delete |
| `Alt` + drag                       | Shift the active curve vertically or horizontally |
| `Ctrl` + drag                      | Scale the active curve vertically |
| `Alt` + Left-click a curve         | Reset its shift and scale to original values |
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
