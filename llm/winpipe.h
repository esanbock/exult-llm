/*
 *  winpipe.h - Non-blocking Windows named-pipe writer for the A/V stream.
 *
 *  Copyright (C) 2026  The Exult Team
 *
 *  This program is free software; you can redistribute it and/or modify
 *  it under the terms of the GNU General Public License as published by
 *  the Free Software Foundation; either version 2 of the License, or
 *  (at your option) any later version.
 *
 *  This program is distributed in the hope that it will be useful,
 *  but WITHOUT ANY WARRANTY; without even the implied warranty of
 *  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 *  GNU General Public License for more details.
 */

/*
 *  Windows has no mkfifo(). The equivalent is a named pipe in the
 *  \\.\pipe\ namespace, which ffmpeg (or any reader) opens like a file:
 *
 *    ffmpeg -f rawvideo ... -i \\.\pipe\exult_video
 *
 *  Exult is the pipe SERVER. It creates the pipe, waits for a reader to
 *  connect without blocking the game loop, writes with a bounded wait, and
 *  when the reader goes away it disconnects and waits for the next one, so a
 *  restarted encoder can reattach on a clean frame boundary - the same
 *  behaviour as the POSIX FIFO path.
 */

#ifndef INCL_LLM_WINPIPE_H
#define INCL_LLM_WINPIPE_H 1

#if defined(USE_LLM_AGENT) && defined(_WIN32)

#	ifndef WIN32_LEAN_AND_MEAN
#		define WIN32_LEAN_AND_MEAN
#	endif
#	include <windows.h>

#	include <cstddef>
#	include <string>

namespace LLM_agent {

	class Win_pipe_writer {
	public:
		Win_pipe_writer() = default;
		Win_pipe_writer(const Win_pipe_writer&)            = delete;
		Win_pipe_writer& operator=(const Win_pipe_writer&) = delete;

		~Win_pipe_writer() {
			close();
		}

		// Map a user-supplied path to a pipe name. "\\.\pipe\x" is used as
		// is; anything else ("/tmp/exult_video.raw", "exult_video") becomes
		// "\\.\pipe\<last path component>".
		static std::string pipe_name(const std::string& path) {
			static const char prefix[] = "\\\\.\\pipe\\";
			if (path.compare(0, sizeof(prefix) - 1, prefix) == 0) {
				return path;
			}
			const size_t slash = path.find_last_of("/\\");
			std::string  base
					= slash == std::string::npos ? path : path.substr(slash + 1);
			if (base.empty()) {
				base = "exult_stream";
			}
			return prefix + base;
		}

		// Create the pipe and start waiting (asynchronously) for a reader.
		// Returns false if the pipe could not be created (e.g. another Exult
		// already owns that name); GetLastError() has the reason.
		bool create(const std::string& name, DWORD out_buffer_size) {
			close();
			pipe_ = CreateNamedPipeA(
					name.c_str(),
					PIPE_ACCESS_OUTBOUND | FILE_FLAG_OVERLAPPED
							| FILE_FLAG_FIRST_PIPE_INSTANCE,
					PIPE_TYPE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS, 1,
					out_buffer_size, 0, 0, nullptr);
			if (pipe_ == INVALID_HANDLE_VALUE) {
				return false;
			}
			event_ = CreateEventA(nullptr, TRUE, FALSE, nullptr);
			if (event_ == nullptr) {
				CloseHandle(pipe_);
				pipe_ = INVALID_HANDLE_VALUE;
				return false;
			}
			start_connect();
			return true;
		}

		bool is_open() const {
			return pipe_ != INVALID_HANDLE_VALUE;
		}

		// True once a reader is attached. Never blocks.
		bool connected() {
			if (!is_open()) {
				return false;
			}
			if (connected_) {
				return true;
			}
			if (!connect_pending_) {
				start_connect();
				return connected_;
			}
			if (WaitForSingleObject(event_, 0) != WAIT_OBJECT_0) {
				return false;    // still waiting for a reader
			}
			DWORD unused     = 0;
			connect_pending_ = false;
			if (GetOverlappedResult(pipe_, &ov_, &unused, FALSE)) {
				connected_ = true;
			} else {
				reset();
			}
			return connected_;
		}

		// Write all of 'len' bytes, waiting at most timeout_ms in total for
		// the reader to drain the pipe. Returns false if nothing is connected
		// or the data could not all be written. If the reader is gone (or,
		// with drop_reader_on_timeout, too slow) the pipe is reset so the next
		// reader starts on a clean boundary.
		bool write_all(
				const void* data, size_t len, DWORD timeout_ms,
				bool drop_reader_on_timeout) {
			if (!connected()) {
				return false;
			}
			const auto* buf      = static_cast<const unsigned char*>(data);
			size_t      off      = 0;
			const ULONGLONG deadline = GetTickCount64() + timeout_ms;
			while (off < len) {
				const size_t chunk_sz = len - off;
				const DWORD  chunk    = chunk_sz > 0x40000000u
												? 0x40000000u
												: static_cast<DWORD>(chunk_sz);
				ZeroMemory(&ov_, sizeof(ov_));
				ov_.hEvent = event_;
				ResetEvent(event_);
				DWORD written = 0;
				if (!WriteFile(pipe_, buf + off, chunk, nullptr, &ov_)) {
					const DWORD err = GetLastError();
					if (err != ERROR_IO_PENDING) {
						reset();    // ERROR_NO_DATA / ERROR_BROKEN_PIPE: reader gone
						return false;
					}
					const ULONGLONG now = GetTickCount64();
					const DWORD     wait
							= now >= deadline
									  ? 0
									  : static_cast<DWORD>(deadline - now);
					if (WaitForSingleObject(event_, wait) != WAIT_OBJECT_0) {
						// Reader stalled. Cancel and wait for the cancel to
						// land so the OVERLAPPED can be reused safely.
						CancelIoEx(pipe_, &ov_);
						GetOverlappedResult(pipe_, &ov_, &written, TRUE);
						if (drop_reader_on_timeout) {
							reset();
						}
						return false;
					}
				}
				if (!GetOverlappedResult(pipe_, &ov_, &written, FALSE)) {
					reset();
					return false;
				}
				off += written;
			}
			return true;
		}

		void close() {
			if (pipe_ != INVALID_HANDLE_VALUE) {
				CancelIoEx(pipe_, nullptr);
				if (connect_pending_) {
					DWORD unused = 0;
					GetOverlappedResult(pipe_, &ov_, &unused, TRUE);
				}
				DisconnectNamedPipe(pipe_);
				CloseHandle(pipe_);
				pipe_ = INVALID_HANDLE_VALUE;
			}
			if (event_ != nullptr) {
				CloseHandle(event_);
				event_ = nullptr;
			}
			connected_       = false;
			connect_pending_ = false;
		}

	private:
		HANDLE     pipe_            = INVALID_HANDLE_VALUE;
		HANDLE     event_           = nullptr;
		OVERLAPPED ov_{};
		bool       connected_       = false;
		bool       connect_pending_ = false;

		void start_connect() {
			ZeroMemory(&ov_, sizeof(ov_));
			ov_.hEvent = event_;
			ResetEvent(event_);
			connected_       = false;
			connect_pending_ = false;
			if (ConnectNamedPipe(pipe_, &ov_)) {
				connected_ = true;
				return;
			}
			switch (GetLastError()) {
			case ERROR_IO_PENDING:
				connect_pending_ = true;
				break;
			case ERROR_PIPE_CONNECTED:
				connected_ = true;
				break;
			default:
				// e.g. ERROR_NO_DATA: a reader connected and left before we
				// noticed. Disconnect so the next attempt starts clean.
				DisconnectNamedPipe(pipe_);
				break;
			}
		}

		// Drop the current reader (if any) and wait for a new one.
		void reset() {
			if (connect_pending_) {
				CancelIoEx(pipe_, &ov_);
				DWORD unused = 0;
				GetOverlappedResult(pipe_, &ov_, &unused, TRUE);
			}
			DisconnectNamedPipe(pipe_);
			start_connect();
		}
	};

}    // namespace LLM_agent

#endif /* USE_LLM_AGENT && _WIN32 */

#endif /* INCL_LLM_WINPIPE_H */
