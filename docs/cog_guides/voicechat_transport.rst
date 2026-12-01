Discord voice chat transport
============================

The VoiceChat transport joins one ordinary guild voice channel per guild. The
calling cog receives each speaker's utterances as raw signed little-endian
16-bit mono PCM at 16 kHz and can play PCM16 WAV replies. Each bot instance
runs its own transport. Speech recognition and synthesis belong to the
separately configured workers.

Configuration and access
------------------------

The transport uses the Discord session already authenticated by Red. Keep the
bot token in the instance's existing authentication configuration. Configure
worker endpoints and access to their credential files in the components that
call them. VoiceChat transport has no settings file or credential of its own.
The calling cog controls access to the channel. The same permission and
ownership checks apply when an operator delegates work to an automation.

The calling cog uses ``await connect_voice(channel, on_utterance)``. The async
callback receives ``(user_id, pcm)`` for a single speaker. ``handle.channel``
identifies the joined channel. Use ``await handle.play_wav(wav_bytes)`` to play
a reply and ``await handle.close()`` to release the connection.

Installation
------------

The native path was tested with CPython 3.11 on Windows x64. The optional
wheels were also resolved for CPython 3.11 on x86-64 Linux. On Windows x64,
CPython 3.15 has no matching davey 0.1.7 wheel; use the verified 3.11
combination for voice. The regular ``dev`` extra does not install voice libraries.

In the bot's virtual environment, install the extra from the checkout containing
this transport. On Debian or Ubuntu, install the distribution's ``libopus0``
package. The Windows discord.py wheel includes an Opus DLL. From the checkout::

    python -m pip install --only-binary=:all: ".[voicechat]"
    python -m pip check
    python -c "import discord, davey, nacl; print(discord.__version__, davey.__version__, nacl.__version__, discord.opus.Decoder.get_opus_version())"

The tested Python packages are discord.py 2.7.1, davey 0.1.7 and PyNaCl 1.5.0.
The optional extra pins the DAVE release to the MLS API used by this discord.py
version. PyPI publishes CPython 3.11 wheels for both x86-64 Linux and Windows.
Install the extra into the bot environment and restart the bot before joining.
The transport requires the Voice States intent, cached members in voice, and
View Channel, Connect and Speak permissions.

DAVE and voice ownership
------------------------

Discord uses DAVE frame encryption in ordinary guild calls. The pinned gateway
handles MLS negotiation. The receiver authenticates the RTP packet with
XChaCha20-Poly1305, maps its SSRC to the user reported by the voice gateway,
and reorders the authenticated frames in that speaker's jitter window before
DAVE decryption and Opus decoding. A change of speaker, SSRC, DAVE session or
MLS epoch discards frames still buffered under the previous mapping.
A missing key or failed authentication drops the frame. Playback requires a
ready DAVE session. Stage channels are outside the transport's scope.

The published ``discord-ext-voice-recv==0.5.2a179`` wheel passes transport-
decrypted bytes directly to its Opus decoder. This adapter uses discord.py's
socket and voice websocket hooks to perform the additional DAVE step. Recheck
these hooks and both media directions before updating the pins.

* `Discord voice protocol <https://docs.discord.com/developers/topics/voice-connections>`_
* `Discord DAVE whitepaper <https://daveprotocol.com/>`_
* `discord.py 2.7.1 gateway <https://github.com/Rapptz/discord.py/blob/v2.7.1/discord/gateway.py>`_
* `davey 0.1.7 distribution <https://pypi.org/project/davey/0.1.7/>`_
* `Voice receive extension wheel <https://pypi.org/project/discord-ext-voice-recv/0.5.2a179/>`_

Joining checks the Discord voice client, the bot's guild voice state and the
Lavalink player registry. An existing connection, including an idle music
player in the requested channel, causes the join to fail. A move or lost voice
session ends capture and discards partial speech. Request a fresh join after
the connection is free. A failed disconnect can be retried through the same
handle while it still owns the connection. On a send error or missing leave
acknowledgment, capture and the local voice socket are stopped. If the original
join also failed before returning a handle, a new join can retry that client's
leave after checking for other owners. The caller receives the original join
error or cancellation even if cleanup also fails.

The bot joins with its microphone and headphones enabled. A server mute or
self-mute prevents the muted member's audio from being accepted. Bot accounts
are ignored. Deafening the bot suspends reception and discards buffered speech.
Immediately before delivering an utterance, the transport checks that the bot
still owns the connection, can listen and has a ready DAVE session, and that the
speaker is still eligible. Cancellation inside one callback allows the next
utterance to be delivered.
The bot respects Discord voice-state settings. A physical headset mute that
sends no speech has no separate Discord event.

Buffers and diagnostics
-----------------------

The receiver maintains independent sequence numbers, a 60 ms jitter window and
an Opus decoder for each of up to 12 active speakers. It waits 550 ms for
silence and splits continuous speech at 15 seconds. Up to five missing packets
can use the decoder's packet loss concealment. The ingress queue holds 128 UDP
packets and the callback queue holds eight completed utterances. A full queue
drops new arrivals. Replies support mono or stereo PCM16 WAV at 8–192 kHz,
up to 120 seconds and 24 MiB, converted in memory during playback. Await the
current reply before starting another. A cancelled player keeps the playback
slot until its last packet has been sent. Overlapping requests fail immediately.

Before joining, VoiceChat installs a process-wide filter for discord.py 2.7.1
raw voice websocket JSON and main-gateway voice state/server events. It remains
active for late gateway updates after a disconnect, including when Red uses
``RED_DPY_DEBUG=1``. Transport failures log fixed messages. Third-party cogs
that subscribe to raw socket events control their own logging.

Qualification
-------------

The repository tests use generated audio, local callbacks and synthetic gateway
events. The native round trip uses two independent davey sessions, a temporary
MLS gateway signing key, a generated stereo waveform and the real Opus codec.
Install the test-only signing library in the development environment and run::

    python -m pip install --only-binary=:all: ".[test,voicechat]" cryptography
    python -m pytest -rs tests/cogs/test_voicechat_connection.py tests/cogs/test_voicechat_transport.py tests/cogs/test_voicechat_dave.py

An automation can run these checks in a disposable environment without logging
in to Discord or calling a worker. Record the commit, package versions and
test counts. Check that all cases in ``test_voicechat_dave.py`` passed, since
pytest skips them when optional dependencies are missing.

An operator with access to a disposable guild and consenting participants can
verify Discord negotiation, audible playback and speaker attribution. Use a
short local WAV and an in-memory callback that counts samples per speaker.
Record observations using temporary participant labels.

#. Start music and confirm a VoiceChat join reports the existing connection
   while music continues. Release the player and join with VoiceChat.
#. Have two humans speak overlapping distinct phrases, then swap speakers.
   Verify separate user IDs and intelligible 16 kHz utterances. Play a short
   local WAV and confirm the participants can hear it.
#. Mute one microphone, then deafen and undeafen the bot. Check that capture
   resumes only for eligible humans. Repeat with another bot present.
#. Move or disconnect the bot while receiving and playing. Rejoin, check that
   old speech is discarded and confirm that Audio can subsequently acquire the
   guild. For capacity testing, repeat at the intended concurrency and record CPU,
   memory, callback latency and audible dropouts.
