#include <windows.h>
#include <stdio.h>
#include <string.h>

static int run_command(const char *cmd) {
    STARTUPINFOA si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESHOWWINDOW;
    si.wShowWindow = SW_HIDE;
    ZeroMemory(&pi, sizeof(pi));

    char mutable_cmd[2048];
    snprintf(mutable_cmd, sizeof(mutable_cmd), "%s", cmd);

    if (!CreateProcessA(NULL, mutable_cmd, NULL, NULL, FALSE, CREATE_NO_WINDOW, NULL, NULL, &si, &pi)) {
        return -1;
    }
    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD exit_code = 1;
    GetExitCodeProcess(pi.hProcess, &exit_code);
    CloseHandle(pi.hProcess);
    CloseHandle(pi.hThread);
    return (int)exit_code;
}

int WINAPI WinMain(HINSTANCE hInst, HINSTANCE hPrev, LPSTR lpCmdLine, int nCmdShow) {
    (void)hInst;
    (void)hPrev;
    (void)lpCmdLine;
    (void)nCmdShow;

    int choice = MessageBoxA(
        NULL,
        "Clear PNC Tender Portal cache?\n\n"
        "This will clear:\n"
        "  - Tender feedback\n"
        "  - Notification email logs\n"
        "  - Fetch history (source runs)\n"
        "  - Saved website & alert settings\n\n"
        "Stored tenders and portals will be kept.",
        "PNC Tender Portal - Clear Cache",
        MB_YESNO | MB_ICONQUESTION
    );
    if (choice != IDYES) {
        return 0;
    }

    char exe_path[MAX_PATH];
    if (GetModuleFileNameA(NULL, exe_path, MAX_PATH) == 0) {
        MessageBoxA(NULL, "Failed to locate executable directory.", "Clear Cache Error", MB_OK | MB_ICONERROR);
        return 1;
    }
    char *last_slash = strrchr(exe_path, '\\');
    if (last_slash) {
        *last_slash = '\0';
    }

    char script_path[MAX_PATH];
    char db_path[MAX_PATH];
    snprintf(script_path, sizeof(script_path), "%s\\scripts\\clear_cache.py", exe_path);
    snprintf(db_path, sizeof(db_path), "%s\\tender_notifier.db", exe_path);

    char cmd[2048];
    snprintf(cmd, sizeof(cmd), "python \"%s\" --db \"%s\"", script_path, db_path);
    int rc = run_command(cmd);
    if (rc == -1) {
        snprintf(cmd, sizeof(cmd), "C:\\Python314\\python.exe \"%s\" --db \"%s\"", script_path, db_path);
        rc = run_command(cmd);
    }

    if (rc != 0) {
        MessageBoxA(
            NULL,
            "Could not clear cache.\nMake sure tender_notifier.db and scripts\\clear_cache.py are in the same folder.",
            "PNC Tender Portal - Clear Cache Error",
            MB_OK | MB_ICONERROR
        );
        return 1;
    }

    MessageBoxA(
        NULL,
        "Cache cleared successfully!\n\n"
        "Cleared: feedback, notification logs, source runs, and app settings.\n"
        "Kept: all stored tenders and portals.",
        "PNC Tender Portal - Cache Cleared",
        MB_OK | MB_ICONINFORMATION
    );
    return 0;
}
