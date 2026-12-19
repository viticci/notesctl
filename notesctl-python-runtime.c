// A fixed NotesCTL entry point with an app-private CPython standard library.
// This tool cannot run caller-provided Python code or a caller-provided archive.
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <CoreFoundation/CoreFoundation.h>
#include <Security/Security.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <mach-o/getsect.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

enum { archive_descriptor = 198 };

static int fail(const char *message) {
    fprintf(stderr, "NotesCTL private runtime: %s\n", message);
    return 70;
}

// Match the whole app to the launch identity already checked by Swift. The
// existing native-helper boundary still has a same-user check-to-use interval.
static bool verified_app(const char *app_path, bool identity_required) {
    const char *expected = getenv("NOTESCTL_CAPABILITY_HOST_CDHASH");
    if (identity_required && (!expected || strlen(expected) != 40)) return false;
    CFURLRef url = CFURLCreateFromFileSystemRepresentation(
        NULL, (const UInt8 *)app_path, (CFIndex)strlen(app_path), true);
    if (!url) return false;
    SecStaticCodeRef code = NULL;
    OSStatus result = SecStaticCodeCreateWithPath(url, kSecCSDefaultFlags, &code);
    CFRelease(url);
    if (result != errSecSuccess || !code) return false;
    result = SecStaticCodeCheckValidity(code,
        kSecCSCheckAllArchitectures | kSecCSStrictValidate | kSecCSCheckNestedCode, NULL);
    CFDictionaryRef info = NULL;
    if (result == errSecSuccess)
        result = SecCodeCopySigningInformation(code, kSecCSSigningInformation, &info);
    bool valid = false;
    if (result == errSecSuccess && info) {
        CFDataRef hash = CFDictionaryGetValue(info, kSecCodeInfoUnique);
        if (hash && CFGetTypeID(hash) == CFDataGetTypeID() && CFDataGetLength(hash) == 20) {
            const UInt8 *bytes = CFDataGetBytePtr(hash);
            char actual[41];
            for (int i = 0; i < 20; ++i) snprintf(actual + i * 2, 3, "%02x", bytes[i]);
            valid = !identity_required || strcmp(actual, expected) == 0;
        }
    }
    if (info) CFRelease(info);
    CFRelease(code);
    return valid;
}

// Each worker reconstructs its own signed-in archive. An inherited descriptor
// or altered argument can never substitute Python code for this fixed payload.
static bool prepare_archive(void) {
    const struct mach_header_64 *header = (const struct mach_header_64 *)_dyld_get_image_header(0);
    unsigned long size = 0;
    const uint8_t *bytes = getsectiondata(header, "__TEXT", "__nctl_pyz", &size);
    if (!bytes || size == 0 || size > 16 * 1024 * 1024) return false;
    char temporary[] = "/private/tmp/notesctl-python-archive.XXXXXX";
    int descriptor = mkstemp(temporary);
    if (descriptor < 0) return false;
    if (unlink(temporary) != 0) { close(descriptor); return false; }
    bool valid = fchmod(descriptor, 0600) == 0;
    size_t offset = 0;
    while (valid && offset < size) {
        ssize_t count = write(descriptor, bytes + offset, size - offset);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) { valid = false; break; }
        offset += (size_t)count;
    }
    if (valid) valid = lseek(descriptor, 0, SEEK_SET) == 0;
    if (valid && descriptor != archive_descriptor)
        valid = dup2(descriptor, archive_descriptor) == archive_descriptor;
    if (descriptor != archive_descriptor) close(descriptor);
    if (valid) valid = fcntl(archive_descriptor, F_SETFD, 0) == 0;
    if (valid) valid = setenv("NOTESCTL_CAPABILITY_ARCHIVE_FD", "198", 1) == 0;
    return valid;
}

static void require_python_status(PyStatus result, PyConfig *config) {
    if (PyStatus_Exception(result)) {
        PyConfig_Clear(config);
        Py_ExitStatusException(result);
    }
}

int main(int argc, char **argv) {
    bool info_only = argc == 2 && strcmp(argv[1], "--runtime-info") == 0;
    if (!info_only && (argc < 5 || strcmp(argv[1], "-I") != 0 ||
        strcmp(argv[2], "-S") != 0 || strcmp(argv[3], "/dev/fd/198") != 0))
        return fail("only a fixed NotesCTL archive entry point is supported");

    char unresolved[PATH_MAX], executable[PATH_MAX], contents[PATH_MAX];
    char app[PATH_MAX], home[PATH_MAX];
    uint32_t capacity = sizeof(unresolved);
    if (_NSGetExecutablePath(unresolved, &capacity) != 0 || !realpath(unresolved, executable))
        return fail("cannot resolve its executable");
    strlcpy(contents, executable, sizeof(contents));
    char *separator = strrchr(contents, '/');
    if (!separator) return fail("invalid executable location");
    *separator = '\0';
    separator = strrchr(contents, '/');
    if (!separator || strcmp(separator + 1, "MacOS") != 0)
        return fail("must run from its signed app");
    *separator = '\0';
    strlcpy(app, contents, sizeof(app));
    separator = strrchr(app, '/');
    if (!separator || strcmp(separator + 1, "Contents") != 0)
        return fail("invalid app location");
    *separator = '\0';
    if (!verified_app(app, !info_only)) return fail("app signature or launch identity changed");
    strlcpy(home, contents, sizeof(home));
    if (strlcat(home, "/Resources/Python", sizeof(home)) >= sizeof(home))
        return fail("runtime path is too long");

    // launchd may provide no UTF-8 locale. Keep note text and filesystem paths
    // UTF-8 in every worker, independently of caller Python/locale settings.
    PyPreConfig preconfig;
    PyPreConfig_InitIsolatedConfig(&preconfig);
    preconfig.utf8_mode = 1;
    PyStatus preinit = Py_PreInitialize(&preconfig);
    if (PyStatus_Exception(preinit)) Py_ExitStatusException(preinit);

    PyConfig config;
    PyConfig_InitIsolatedConfig(&config);
    config.site_import = 0;
    config.write_bytecode = 0;
    config.parse_argv = 0;
    config.install_signal_handlers = 1;
    require_python_status(PyConfig_SetBytesString(&config, &config.home, home), &config);
    require_python_status(PyConfig_SetBytesString(&config, &config.executable, executable), &config);
    if (info_only) {
        // No Notes work and no caller code. Used by installation and doctor.
        require_python_status(PyConfig_SetBytesString(&config, &config.run_command,
            "import json,platform,sqlite3,ssl,sys; print(json.dumps({'kind':'bundled-cpython',"
            "'version':platform.python_version(),'architecture':platform.machine(),"
            "'isolated':bool(sys.flags.isolated),'paths':sys.path,'sqlite':sqlite3.sqlite_version,"
            "'utf8Mode':bool(sys.flags.utf8_mode),'filesystemEncoding':sys.getfilesystemencoding(),"
            "'stdioEncoding':[sys.stdin.encoding,sys.stdout.encoding,sys.stderr.encoding],"
            "'ssl':ssl.OPENSSL_VERSION}))"), &config);
    } else {
        if (!prepare_archive()) { PyConfig_Clear(&config); return fail("cannot prepare its fixed archive"); }
        require_python_status(PyConfig_SetBytesArgv(&config, argc - 3, argv + 3), &config);
        require_python_status(PyConfig_SetBytesString(&config, &config.run_filename, "/dev/fd/198"), &config);
    }
    PyStatus result = Py_InitializeFromConfig(&config);
    PyConfig_Clear(&config);
    if (PyStatus_Exception(result)) Py_ExitStatusException(result);
    return Py_RunMain();
}
