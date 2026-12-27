---
title: Tautulli Login
sidebar_label: Tautulli Login
---

# Tautulli Login

Starting with Tautulli v2.19.0, a new install will generate a temporary random password that is used to login to access the setup wizard. You will be asked to set up your own username and password in the setup wizard.

Similarly for any previous install without a password set, upgrading to Tautulli v2.19.0 will generate a temporary random password that is used to login. This will only occur once for this upgrade. It is recommended to change the password in the settings after logging in or you may choose to clear the password again.

Without a password, Tautulli only accepts connections from your local network. To allow other connections without a password, shut down Tautulli and set `allow_public_no_password = 1` in the `config.ini` file.

The temporary password will be printed out in the Tautulli logs.

Example:

```
****************************************************
* Setup wizard login                               *
* Username: tautulli    Password: Dl4Cw4ubsuUVpb8R *
****************************************************
```

You can find the `tautulli.log` file in the following locations depending on the method you used to install Tautulli:

* Windows exe: `%LOCALAPPDATA%\Tautulli\logs\tautulli.log`
* macOS pkg: `~/Library/Application Support/Tautulli/logs/tautulli.log`
* Snap: `/root/snap/tautulli/common/Tautulli/logs/tautulli.log`
* Flatpak: `/home/<username>/.var/app/com.tautulli.Tautulli/data/logs/tautulli.log` where `<username>` is your system username
* Docker: `<path-to-data>/logs/tautulli.log` where `<path-to-data>` is the folder from your bind volume mount
* Git or zip based installation: `<install-directory>/logs/tautulli.log` where `<install-directory>` is the folder where you cloned the git repository or extracted the zip file