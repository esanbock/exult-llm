/*
 *  audiostream.cc - Raw PCM feed for the live A/V stream.
 *
 *  Copyright (C) 2026  The Exult Team
 *
 *  This program is free software; you can redistribute it and/or modify
 *  it under the terms of the GNU General Public License as published by
 *  the Free Software Foundation; either version 2 of the License, or
 *  (at your option) any later version.
 */

#ifdef HAVE_CONFIG_H
#	include <config.h>
#endif

#ifdef USE_LLM_AGENT

#include "audiostream.h"

#include <iostream>
#include <cstring>
#include <string>

#ifdef _WIN32
#	include "winpipe.h"

#	include <condition_variable>
#	include <deque>
#	include <mutex>
#	include <thread>
#	include <vector>
#else
#	include <cerrno>
#	include <fcntl.h>
#	include <poll.h>
#	include <sys/stat.h>
#	include <sys/types.h>
#	include <unistd.h>
#endif

using std::cerr;
using std::endl;
using std::string;

namespace {
	int    g_fd      = -1;
	bool   g_enabled = false;
	int    g_rate    = 48000;
	int    g_channels = 2;
	string g_path;
#ifdef _WIN32
	// The audio callback runs with the mixer's lock held, so it must never wait
	// for the encoder: ffmpeg stops reading sound while it waits for the next
	// picture, the main thread cannot draw that picture while it waits for the
	// mixer's lock (to start a sound effect), and everything stands still. The
	// callback only queues the sound; this thread feeds the pipe.
	struct Audio_feeder {
		LLM_agent::Win_pipe_writer             pipe;    // Named-pipe server.
		std::mutex                             mtx;
		std::condition_variable                ready;
		std::deque<std::vector<unsigned char>> blocks;
		size_t                                 queued = 0;    // Bytes in blocks.

		void run() {
			for (;;) {
				std::vector<unsigned char> block;
				{
					std::unique_lock<std::mutex> lock(mtx);
					ready.wait(lock, [this] {
						return !blocks.empty();
					});
					block = std::move(blocks.front());
					blocks.pop_front();
					queued -= block.size();
				}
				// Whole blocks only: part of one would shift every sample after
				// it. With no reader attached this returns at once.
				pipe.write_all(block.data(), block.size(), INFINITE, false);
			}
		}
	};

	// Never freed: its thread runs until the process ends.
	Audio_feeder* g_feeder = nullptr;
#endif
}    // namespace

namespace LLM_agent {

	bool AudioStream_init(const string& fifo_path, int rate, int channels) {
#ifdef _WIN32
		// No FIFOs on Windows: serve the PCM on a named pipe instead.
		g_rate     = rate > 0 ? rate : 48000;
		g_channels = channels > 0 ? channels : 2;
		g_path     = Win_pipe_writer::pipe_name(fifo_path);
		if (g_feeder) {
			g_enabled = true;    // already serving
			return true;
		}
		auto* feeder = new Audio_feeder;
		if (!feeder->pipe.create(g_path, 1024 * 1024)) {
			cerr << "LLM audio stream: CreateNamedPipe(" << g_path
				 << ") failed, error " << GetLastError() << endl;
			delete feeder;
			return false;
		}
		std::thread(&Audio_feeder::run, feeder).detach();
		g_feeder  = feeder;
		g_enabled = true;
		cerr << "LLM audio stream: raw s16le PCM FIFO at " << g_path
			 << " (named pipe, " << g_rate << " Hz, " << g_channels << " ch)"
			 << endl;
		return true;
#else
		g_rate     = rate > 0 ? rate : 48000;
		g_channels = channels > 0 ? channels : 2;
		g_path     = fifo_path;
		if (mkfifo(fifo_path.c_str(), 0600) != 0 && errno != EEXIST) {
			cerr << "LLM audio stream: mkfifo(" << fifo_path
				 << ") failed: " << strerror(errno) << endl;
			return false;
		}
		g_fd      = ::open(fifo_path.c_str(), O_WRONLY | O_NONBLOCK);
		g_enabled = true;    // retry the open in _write until a reader attaches
		cerr << "LLM audio stream: raw s16le PCM FIFO at " << fifo_path << " ("
			 << g_rate << " Hz, " << g_channels << " ch)" << endl;
		return true;
#endif
	}

	void AudioStream_write(const int16_t* pcm, uint32_t bytes) {
#ifndef _WIN32
		if (!g_enabled || !pcm || bytes == 0) {
			return;
		}
		// Lazily (re)open until a reader (ffmpeg) attaches.
		if (g_fd < 0) {
			g_fd = ::open(g_path.c_str(), O_WRONLY | O_NONBLOCK);
			if (g_fd < 0) {
				return;    // no reader yet
			}
#	ifdef F_SETPIPE_SZ
			// Large pipe (try 8MB, ~40s of 48k stereo) so encoder jitter can't
			// fill it and force dropped audio blocks. Kernel may cap this.
			fcntl(g_fd, F_SETPIPE_SZ, 8 * 1024 * 1024);
#	endif
		}
		// Write the whole block. This runs on the audio callback thread, so we
		// can't block indefinitely, but audio tolerates a short wait far better
		// than a dropped block (which is an audible click/cutoff). Retry for up
		// to ~40ms on a full pipe before giving up on this block.
		const auto*  buf = reinterpret_cast<const unsigned char*>(pcm);
		size_t       off = 0;
		int          tries = 0;
		while (off < bytes) {
			const ssize_t n = ::write(
					g_fd, buf + off, static_cast<size_t>(bytes) - off);
			if (n > 0) {
				off += static_cast<size_t>(n);
			} else if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
				if (++tries > 8) {
					break;    // reader far behind; drop rest of this block
				}
				struct pollfd pfd{g_fd, POLLOUT, 0};
				poll(&pfd, 1, 2);
			} else {
				::close(g_fd);
				g_fd = -1;
				return;    // reader gone; reopen later
			}
		}
#else
		if (!g_enabled || !pcm || bytes == 0) {
			return;
		}
		// Audio callback thread: queue and return (see Audio_feeder). If the
		// reader is more than ~5 seconds behind, drop this block.
		const size_t limit = static_cast<size_t>(g_rate) * g_channels * 2 * 5;
		const auto*  buf   = reinterpret_cast<const unsigned char*>(pcm);
		{
			const std::lock_guard<std::mutex> lock(g_feeder->mtx);
			if (g_feeder->queued + bytes > limit) {
				return;
			}
			g_feeder->blocks.emplace_back(buf, buf + bytes);
			g_feeder->queued += bytes;
		}
		g_feeder->ready.notify_one();
#endif
	}

	void AudioStream_close() {
#ifdef _WIN32
		// The mixer may still be calling AudioStream_write on the audio
		// thread, so only stop writing here; the pipe handle is released by
		// the OS when Exult exits (the reader then sees end-of-file).
		g_enabled = false;
#else
		if (g_fd >= 0) {
			::close(g_fd);
			g_fd = -1;
		}
		if (!g_path.empty()) {
			::unlink(g_path.c_str());
		}
		g_enabled = false;
#endif
	}

	bool AudioStream_running() {
		return g_enabled;
	}

}    // namespace LLM_agent

#endif /* USE_LLM_AGENT */
