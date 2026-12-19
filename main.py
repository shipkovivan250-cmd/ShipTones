import multiprocessing
import sys


def main():
    # Служебный режим самообновления: этот же exe (запущенный как скрытый
    # помощник, без окна) дожидается выхода основного процесса, подменяет
    # старый exe новым и перезапускает приложение. Без PowerShell и без
    # мелькающих консольных окон.
    if len(sys.argv) >= 5 and sys.argv[1] == "--apply-update":
        from updater import run_apply_update_helper
        return run_apply_update_helper(sys.argv[2], sys.argv[3], sys.argv[4])

    import webapp
    webapp.main()
    return 0


if __name__ == "__main__":
    multiprocessing.freeze_support()
    try:
        code = main()
        if code:
            sys.exit(code)
    except Exception as e:
        import traceback
        from config import logger
        logger.critical(f"Fatal crash: {traceback.format_exc()}")
        try:
            import tkinter as tk
            from tkinter import messagebox
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror("ShipTones Crash", f"Критическая ошибка:\n{e}\n\nПодробности в shiptones.log")
            root.destroy()
        except Exception:
            pass
