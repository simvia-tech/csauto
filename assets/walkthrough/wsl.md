# Windows: native or WSL

csauto runs on Windows directly with **code_saturne installed by its Windows installer**: csauto finds it in its installation folder (`%LOCALAPPDATA%\Programs\code_saturne\<version>` by default), without any PATH setting. Stay in this window and follow the next steps of this guide.

**code_aster, Docker and Apptainer** run inside WSL, the Linux that ships with Windows:

1. Install WSL from a PowerShell window, then restart:

   ```powershell
   wsl --install
   ```

2. Install the [WSL extension](https://marketplace.visualstudio.com/items?itemName=ms-vscode-remote.remote-wsl) for VS Code.
3. Click **Connect to WSL**, or run **WSL: Connect to WSL** from the Command Palette, then open your project folder there.
4. Install csauto in the WSL window when VS Code offers it, and follow the next steps of this guide there.

For Docker, install [Docker Desktop](https://docs.docker.com/desktop/features/wsl/) and turn on its WSL integration.
