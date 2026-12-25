#include "atomic_write.h"

#include "cfb_writer.h"

#include <cerrno>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <system_error>

#if defined(_WIN32)
#include <fcntl.h>
#include <io.h>
#include <process.h>
#include <sys/stat.h>
#else
#include <fcntl.h>
#include <unistd.h>
#endif

namespace mppwrite {

namespace {

long process_id() {
#if defined(_WIN32)
    return static_cast<long>(_getpid());
#else
    return static_cast<long>(::getpid());
#endif
}

std::vector<std::uint8_t> read_bytes(std::string const& path) {
    std::ifstream input(path, std::ios::binary);
    if (!input) {
        throw Error("cannot re-read '" + path + "'");
    }
    std::vector<std::uint8_t> bytes;
    bytes.assign(std::istreambuf_iterator<char>(input),
                 std::istreambuf_iterator<char>());
    if (input.bad()) {
        throw Error("cannot re-read '" + path + "'");
    }
    return bytes;
}

}  // namespace

std::string atomic_temp_path(std::string const& path) {
    return path + ".tmp-" + std::to_string(process_id());
}

void write_file_atomically(std::string const& path,
                           std::vector<std::uint8_t> const& bytes,
                           AtomicWriteVerifier const& verify) {
    if (path.empty()) {
        throw Error("cannot write an empty path");
    }
    const std::string temp = atomic_temp_path(path);
    /* Remove only a file this call created: the temporary name can already be
     * occupied by something the caller owns (a directory in the W33 test), and
     * deleting that would itself be a data-loss bug. */
    bool created = false;
    auto cleanup = [&temp, &created]() {
        if (!created) {
            return;
        }
        std::error_code ignored;
        std::filesystem::remove(temp, ignored);
    };

    try {
        {
            /* RW33-1 / R33-8: create the temporary file exclusively, so a file
             * already sitting at <target>.tmp-<pid> (a stale temp from an
             * earlier crash with the same pid, or a file the caller owns) is
             * never truncated, overwritten or removed.  `created` becomes true
             * only after this exclusive create succeeds. */
#if defined(_WIN32)
            int const fd = ::_open(temp.c_str(),
                                    _O_WRONLY | _O_CREAT | _O_EXCL | _O_BINARY,
                                    _S_IREAD | _S_IWRITE);
#else
            int const fd = ::open(temp.c_str(), O_WRONLY | O_CREAT | O_EXCL, 0666);
#endif
            if (fd < 0) {
                throw Error("cannot write '" + path + "': the temporary file '" +
                            temp + "' cannot be created; the target is unchanged");
            }
            created = true;
            std::size_t offset = 0;
            while (offset < bytes.size()) {
                std::size_t const remaining = bytes.size() - offset;
                std::size_t const chunk =
                    remaining > (1u << 30) ? (1u << 30) : remaining;
#if defined(_WIN32)
                int const written = ::_write(
                    fd, bytes.data() + offset, static_cast<unsigned int>(chunk));
#else
                ssize_t const written = ::write(fd, bytes.data() + offset, chunk);
#endif
                if (written < 0) {
                    if (errno == EINTR) {
                        continue;
                    }
#if defined(_WIN32)
                    ::_close(fd);
#else
                    ::close(fd);
#endif
                    throw Error("short write to '" + temp +
                                "'; the target '" + path + "' is unchanged");
                }
                if (written == 0) {
#if defined(_WIN32)
                    ::_close(fd);
#else
                    ::close(fd);
#endif
                    throw Error("short write to '" + temp +
                                "'; the target '" + path + "' is unchanged");
                }
                offset += static_cast<std::size_t>(written);
            }
#if defined(_WIN32)
            int const close_result = ::_close(fd);
#else
            int const close_result = ::close(fd);
#endif
            if (close_result != 0) {
                throw Error("cannot close '" + temp + "'; the target '" + path +
                            "' is unchanged");
            }
        }

        std::vector<std::uint8_t> const reread = read_bytes(temp);
        if (reread != bytes) {
            throw Error("the temporary file '" + temp + "' re-reads as " +
                        std::to_string(reread.size()) + " bytes, not the " +
                        std::to_string(bytes.size()) +
                        " written; the target '" + path + "' is unchanged");
        }
        if (verify) {
            const std::string reason = verify(reread);
            if (!reason.empty()) {
                throw Error("the written file failed its self-check (" + reason +
                            "); the target '" + path + "' is unchanged");
            }
        }

        std::error_code rename_error;
        std::filesystem::rename(temp, path, rename_error);
        if (rename_error) {
            throw Error("cannot replace '" + path + "' with '" + temp + "': " +
                        rename_error.message() + "; the previous file is unchanged");
        }
    } catch (...) {
        cleanup();
        throw;
    }
}

}  // namespace mppwrite
