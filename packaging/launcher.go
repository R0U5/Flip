// Flip launcher - tiny native launcher for the packaged app.
// Console subsystem (CLI app): output stays visible in the console window.
//   - resolves the install dir (dir of this exe)
//   - verifies the runtime (app\FlipApp.exe + version.json)
//   - single instance via named mutex
//   - logs to %LOCALAPPDATA%\Flip\logs\launcher.log
//   - migrates config.json / token_cache.json from the install dir on first run
//   - friendly error dialog on failure, --selftest exits 0 on success
package main

import (
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

const (
	appName    = "Flip"
	appExeRel  = `app\FlipApp.exe`
	verFile    = "version.json"
	mutexName  = `Local\Flip_Launcher_Mutex`
	exampleRel = "config.example.json"
)

var (
	kernel32                = syscall.NewLazyDLL("kernel32.dll")
	user32                  = syscall.NewLazyDLL("user32.dll")
	procCreateMutexW        = kernel32.NewProc("CreateMutexW")
	procWaitForSingleObject = kernel32.NewProc("WaitForSingleObject")
	procMessageBoxW         = user32.NewProc("MessageBoxW")
)

func main() {
	// Only --selftest is ours; every other argument passes through to the app.
	selftest := false
	pass := make([]string, 0, len(os.Args))
	for _, a := range os.Args[1:] {
		if a == "--selftest" || a == "-selftest" {
			selftest = true
			continue
		}
		pass = append(pass, a)
	}
	if selftest {
		os.Exit(runSelftest())
	}

	// Single instance.
	h, err := createMutex(mutexName)
	if err != nil {
		fatal("Could not create single-instance lock: " + err.Error())
	}
	r, _, _ := procWaitForSingleObject.Call(h, 0)
	if r == 0x102 { // WAIT_TIMEOUT
		fatal(appName + " is already running.")
	}
	defer syscall.CloseHandle(syscall.Handle(h))

	installDir, err := installDir()
	if err != nil {
		fatal("Could not resolve the install directory: " + err.Error())
	}
	logDir := filepath.Join(localDir(), "logs")
	_ = os.MkdirAll(logDir, 0o755)
	// Informational lines go to the log file only (this is a CLI app; stderr
	// belongs to the app itself). Fatal errors still print and show a dialog.
	logf := func(format string, a ...any) {
		line := fmt.Sprintf(format, a...)
		if f, e := os.OpenFile(filepath.Join(logDir, "launcher.log"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644); e == nil {
			fmt.Fprintf(f, "%s %s\n", now(), line)
			f.Close()
		}
	}

	appExe := filepath.Join(installDir, appExeRel)
	if _, e := os.Stat(appExe); e != nil {
		fatal("Runtime not found at " + appExe + ". Reinstall " + appName + ".")
	}
	if _, e := os.Stat(filepath.Join(installDir, verFile)); e != nil {
		fatal("Installation is incomplete (version.json missing). Reinstall " + appName + ".")
	}

	cfgDir := configDir()
	if e := os.MkdirAll(cfgDir, 0o755); e != nil {
		fatal("Could not create " + cfgDir + ": " + e.Error())
	}
	if e := os.MkdirAll(localDir(), 0o755); e != nil {
		fatal("Could not create " + localDir() + ": " + e.Error())
	}
	created := migrate(installDir, cfgDir)
	if created {
		logf("migrated config to %s", filepath.Join(cfgDir, "config.json"))
	}

	// First run (or placeholder config): guide the user instead of launching
	// the bot into an auth failure. Only when no arguments were passed.
	cfgPath := filepath.Join(cfgDir, "config.json")
	if len(pass) == 0 && needsSetup(cfgPath) {
		infoBox("First run: Flip needs your Twitch settings.\n\n" +
			"A config file is ready at:\n" + cfgPath + "\n\n" +
			"Edit it (username, channel, token or client_id/client_secret), save, " +
			"then start Flip again.\n\nNotepad will open the file now.")
		if e := exec.Command("notepad.exe", cfgPath).Start(); e != nil {
			logf("could not start notepad: %v", e)
		}
		return
	}
	logf("launching %s", appExe)

	cmd := exec.Command(appExe, pass...)
	cmd.Dir = installDir
	cmd.Env = append(os.Environ(),
		"FLIP_CONFIG_DIR="+cfgDir,
		"FLIP_LOCAL_DIR="+localDir(),
	)
	cmd.Stdin = os.Stdin
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	if e := cmd.Run(); e != nil {
		logf("launch failed: %v", e)
		fatal("Failed to launch " + appName + ":\n" + e.Error())
	}
}

func runSelftest() int {
	passed, failed := 0, 0
	check := func(name string, ok bool, detail string) {
		if ok {
			fmt.Printf("[PASS] %s\n", name)
			passed++
		} else {
			if detail == "" {
				detail = "failed"
			}
			fmt.Printf("[FAIL] %s: %s\n", name, detail)
			failed++
		}
	}

	h, err := createMutex(`Local\Flip_Launcher_Selftest_Mutex`)
	check("single-instance mutex", err == nil, fmt.Sprint(err))
	if err == nil {
		syscall.CloseHandle(syscall.Handle(h))
	}

	dir, err := installDir()
	check("install dir resolved", err == nil && dir != "", fmt.Sprint(err))

	_, err = os.Stat(filepath.Join(dir, appExeRel))
	check("runtime present ("+appExeRel+")", err == nil, fmt.Sprint(err))

	ver, err := readVersion(filepath.Join(dir, verFile))
	check("version.json readable", err == nil && ver != "", fmt.Sprint(err))

	logDir := filepath.Join(localDir(), "logs")
	err = os.MkdirAll(logDir, 0o755)
	if err == nil {
		f, e2 := os.CreateTemp(logDir, "selftest-*.tmp")
		if e2 == nil {
			f.Close()
			os.Remove(f.Name())
		}
		err = e2
	}
	check("log dir writable", err == nil, fmt.Sprint(err))

	err = os.MkdirAll(configDir(), 0o755)
	check("config dir writable", err == nil, fmt.Sprint(err))

	example, err := os.Stat(filepath.Join(dir, exampleRel))
	check("config.example.json present", err == nil && !example.IsDir(), fmt.Sprint(err))

	fmt.Printf("Flip launcher self-test: %d passed, %d failed\n", passed, failed)
	if failed > 0 {
		return 1
	}
	return 0
}

func installDir() (string, error) {
	exe, err := os.Executable()
	if err != nil {
		return "", err
	}
	if resolved, e := filepath.EvalSymlinks(exe); e == nil {
		exe = resolved
	}
	return filepath.Dir(exe), nil
}

func configDir() string {
	if d := os.Getenv("FLIP_CONFIG_DIR"); d != "" {
		return d
	}
	if a := os.Getenv("APPDATA"); a != "" {
		return filepath.Join(a, appName)
	}
	return filepath.Join(localDir(), "config")
}

func localDir() string {
	if d := os.Getenv("FLIP_LOCAL_DIR"); d != "" {
		return d
	}
	if l := os.Getenv("LOCALAPPDATA"); l != "" {
		return filepath.Join(l, appName)
	}
	return "."
}

// migrate copies install-dir config artifacts into the writable %APPDATA% dir
// on first run, without ever overwriting an existing user config.
// It reports whether a new config.json was created.
func migrate(installDir, cfgDir string) bool {
	created := false
	dst := filepath.Join(cfgDir, "config.json")
	if _, err := os.Stat(dst); err != nil {
		src := filepath.Join(installDir, "config.json")
		if b, e := os.ReadFile(src); e == nil {
			_ = os.WriteFile(dst, b, 0o644)
			created = true
		} else if b, e := os.ReadFile(filepath.Join(installDir, exampleRel)); e == nil {
			_ = os.WriteFile(dst, b, 0o644)
			created = true
		}
	}
	// token_cache.json: copy over once if the local copy does not exist.
	ltc := filepath.Join(localDir(), "token_cache.json")
	if _, err := os.Stat(ltc); err != nil {
		if b, e := os.ReadFile(filepath.Join(installDir, "token_cache.json")); e == nil {
			_ = os.WriteFile(ltc, b, 0o644)
		}
	}
	return created
}

// needsSetup is true while config.json still holds the example placeholders
// (or cannot be read), i.e. the user has not configured Twitch credentials yet.
func needsSetup(path string) bool {
	b, err := os.ReadFile(path)
	if err != nil {
		return true
	}
	s := string(b)
	for _, p := range []string{
		"your_twitch_username",
		"paste_your_chat_token_here",
		"your_twitch_app_client_id",
		"your_twitch_app_client_secret",
		"\"twitch_channel\"",
	} {
		if strings.Contains(s, p) {
			return true
		}
	}
	return false
}

func readVersion(path string) (string, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return "", err
	}
	var v struct {
		Version string `json:"version"`
	}
	if err := json.Unmarshal(b, &v); err != nil {
		return "", err
	}
	return strings.TrimSpace(v.Version), nil
}

func now() string {
	return time.Now().Format("2006-01-02 15:04:05")
}

func createMutex(name string) (uintptr, error) {
	p, err := syscall.UTF16PtrFromString(name)
	if err != nil {
		return 0, err
	}
	h, _, e := procCreateMutexW.Call(0, 0, uintptr(unsafe.Pointer(p)))
	if h == 0 {
		return 0, e
	}
	return h, nil
}

func messageBox(text string) {
	title, _ := syscall.UTF16PtrFromString(appName + " - Error")
	t, _ := syscall.UTF16PtrFromString(text)
	procMessageBoxW.Call(0, uintptr(unsafe.Pointer(t)), uintptr(unsafe.Pointer(title)), 0x10|0x40000)
}

func infoBox(text string) {
	title, _ := syscall.UTF16PtrFromString(appName)
	t, _ := syscall.UTF16PtrFromString(text)
	procMessageBoxW.Call(0, uintptr(unsafe.Pointer(t)), uintptr(unsafe.Pointer(title)), 0x40|0x40000)
}

func fatal(msg string) {
	fmt.Fprintln(os.Stderr, appName+": "+msg)
	messageBox(msg)
	os.Exit(1)
}
