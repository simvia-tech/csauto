# Windows: native or WSL

csauto runs on Windows directly with **code_saturne or code_aster installed by their Windows installers**: csauto finds them in their installation folders (`%LOCALAPPDATA%\Programs\code_saturne\<version>` and `%LOCALAPPDATA%\code_aster` by default), without any PATH setting. Stay in this window and follow the next steps of this guide.

**Docker and Apptainer** run inside WSL, the Linux that ships with Windows:

1. Install WSL from a PowerShell window, then restart:

   ```powershell
   wsl --install
   ```

2. Install the [WSL extension](https://marketplace.visualstudio.com/items?itemName=ms-vscode-remote.remote-wsl) for VS Code.
3. Click **Connect to WSL**, or run **WSL: Connect to WSL** from the Command Palette, then open your project folder there.
4. Install csauto in the WSL window when VS Code offers it, and follow the next steps of this guide there.

For Docker, install [Docker Desktop](https://docs.docker.com/desktop/features/wsl/) and turn on its WSL integration.
