# Chatlytics is installed

One step left: `hermes chatlytics setup`. It asks for what is missing, such as your number, and can restart the gateway.

Does it say that `chatlytics` isn't a command? Then the plugin is installed but not switched on, for example because the
question about Python packages was answered with no. Run `hermes plugins enable chatlytics` and try again.

Something wrong? Run `hermes chatlytics doctor`.
