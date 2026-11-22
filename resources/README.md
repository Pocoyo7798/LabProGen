# Qt resources

`icons/arrow_down_mit.svg` is the editable source for the combo-box arrow.
`icons/arrow_down_mit.png` is its transparent 24×24 rendering. Both are original
LabProGen resources under the [MIT License](../LICENSE), Copyright (c) 2026
Daniel Pereira Costa and Pedro Tavares.

`icons/checkmark.svg` is the original MIT-licensed checkbox indicator, using the
application's purple accent while retaining a white checkbox background.
Copyright (c) 2026 Daniel Pereira Costa and Pedro Tavares.

`resources.qrc` includes the arrow PNG and checkmark SVG. The committed
`labprogen/resources_rc.py` registers them for source, installed and PyInstaller
runs. The interface loads the arrow PNG and the checkmark SVG from the compiled
Qt resources.

After modifying an icon or the QRC, regenerate the resource module from the
repository root and commit it together with the source assets:

```bash
uv run pyside6-rcc resources/resources.qrc -o labprogen/resources_rc.py
```
