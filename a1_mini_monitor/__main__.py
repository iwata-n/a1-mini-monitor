import subprocess

from .monitor import main


try:
    raise SystemExit(main())
except KeyboardInterrupt:
    pass
except (OSError, RuntimeError, subprocess.SubprocessError) as err:
    raise SystemExit(str(err))
