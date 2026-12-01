# Python 3.11 or newer

Check which Python you have in a terminal:

```sh
python3 --version
```

If it is missing or older than 3.11:

- **Ubuntu or Debian:** `sudo apt install python3` (Ubuntu 24.04 and Debian 13 ship 3.12 or newer).
- **Fedora or RHEL:** `sudo dnf install python3.12`.
- **macOS:** `brew install python@3.13`, or the installer from [python.org](https://www.python.org/downloads/).
- **A cluster:** look for a module, for example `module avail python`, then `module load python/3.12`.

- **Windows:** the installer from [python.org](https://www.python.org/downloads/), or `winget install -e --id Python.Python.3.13` in a terminal. csauto finds it through the `py` launcher, without any PATH setting. In a WSL window or on a remote machine, Python is needed on that side instead.

Using a module or a conda environment? Point the `csauto.pythonPath` setting to an interpreter that has csauto installed (the wheel from the [releases page](https://github.com/simvia-tech/csauto/releases), with `pip install "csauto-<version>-py3-none-any.whl[web]"`), and csauto skips its own environment.
