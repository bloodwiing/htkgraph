import sys

from PySide6.QtWidgets import QApplication

from app.core.win_taskbar import set_app_user_model_id
from app.main_window import MainWindow


def main() -> None:
    set_app_user_model_id("HTKGraph.App.1")

    app = QApplication(sys.argv)
    app.setApplicationName("HTK Graph")
    app.setOrganizationName("HTKGraph")

    win = MainWindow()
    win.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
