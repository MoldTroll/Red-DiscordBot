Discord voice chat transport
============================

The VoiceChat transport joins one ordinary guild voice channel per guild. The
calling cog receives consenting speakers' utterances as raw signed little-endian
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

The calling cog supplies callbacks for receiving speech and enforcing consent.

.. code-block:: python

    handle = await connect_voice(
        channel, on_utterance, consent_for=lookup, on_leave=invalidate, can_play=permitted
    )

The read-only, synchronous ``lookup(user_id)`` runs on the socket thread and
the event loop. It returns a unique object for the current consent of a single
speaker in this bot's channel session. Return ``None`` when the speaker is
ineligible. Omitting the lookup blocks all incoming audio.

The async callback receives ``(user_id, pcm, token)`` for a single speaker.
Check the same token by identity through every processing step. On the event
loop, revoke the token and call ``handle.forget(user_id)``. Call it again
immediately after publishing a new token to discard concurrent socket reads.
The same rule applies when changing permission to record. The voice gateway
calls ``invalidate(user_id)`` on disconnect. The cog also handles guild
membership, channel departures and permission changes. Cancel affected work
and call ``handle.stop_playback()`` to stop any affected reply.

VoiceChat enables timing with ``handle.track_utterances(capture, names)`` before
accepting consent. The synchronous, read-only ``names()`` supplies a snapshot
at socket admission. If the names change, pending frames with the old
snapshot are discarded. On the event loop, ``capture(token, started, names=...)`` returns
a receipt for the first voiced frame or ``None`` to skip the segment.
Delivery then adds the keyword arguments ``receipt`` and ``ended``.
Both timestamps use the local socket's monotonic clock. The end marks
the last voiced frame, excluding trailing silence. The method returns
the maximum expected local packet and jitter buffer delay in seconds.

The audio thread calls ``permitted()`` after encryption, immediately before
each UDP send. It must check all speakers whose consent the reply depends on
without blocking or waiting for the event loop. A missing callback, an
exception or any result other than ``True`` blocks the rest of that reply,
even if permissions return before the player exits.

``handle.channel`` identifies the joined channel. Use
``await handle.play_wav(wav_bytes)`` to play a reply and
``await handle.close()`` to release the connection.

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
VoiceChat requires the Guilds, Server Members and Voice States intents, cached members in voice, and
View Channel, Connect and Speak permissions.

DAVE and voice ownership
------------------------

Discord uses DAVE frame encryption in ordinary guild calls. The pinned gateway
handles MLS negotiation. The socket callback checks the SSRC against the voice
gateway's user mapping and checks consent before queuing encrypted audio.
Unknown and ineligible speakers are dropped. The receiver verifies the
captured token, speaker, session and epoch, authenticates the RTP packet with
XChaCha20-Poly1305 and reorders the authenticated frames in that speaker's jitter window before
DAVE decryption and Opus decoding. A change of speaker, SSRC, DAVE session or
MLS epoch discards frames still buffered under the previous mapping.
A missing key or failed authentication drops the frame. Playback requires a
ready DAVE session. Stage channels are outside the transport's scope.

The published ``discord-ext-voice-recv==0.5.2a179`` wheel passes transport-
decrypted bytes directly to its Opus decoder. This adapter uses discord.py's
socket and voice websocket hooks to perform the additional DAVE step. Starting
with davey 0.2.0, the gateway integration must prepare the transition after a
commit or welcome and execute it when instructed by the gateway. Transition ID
zero takes effect on preparation. Before updating the pins, verify these calls
in the candidate discord.py release. Test both native media directions,
out-of-order and wrapping RTP sequences, and a live in-call epoch change with
the candidate versions. The davey 0.2.0 release also fixes nonce reuse when
the encryption key for the same epoch is reinstalled. The current 0.1.7 pin
predates this fix. Qualify a combination containing the fix before production
use.

* `Discord voice protocol <https://docs.discord.com/developers/topics/voice-connections>`_
* `Discord DAVE whitepaper <https://daveprotocol.com/>`_
* `discord.py 2.7.1 gateway <https://github.com/Rapptz/discord.py/blob/v2.7.1/discord/gateway.py>`_
* `davey 0.1.7 distribution <https://pypi.org/project/davey/0.1.7/>`_
* `davey 0.2.0 transition API changes <https://github.com/Snazzah/davey/releases/tag/py-0.2.0>`_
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
speaker, consent token, SSRC, session and MLS epoch still match the captured audio. A speaker
leaving discards that speaker's queued audio. Cancellation inside one callback
allows the next utterance to be delivered.
The bot reads Discord's voice state. Muting a hardware microphone can stop
speech at the source without changing Discord's mute flags. Turning down
headphone output affects only the wearer.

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
slot until the player thread finishes. Stopping playback blocks further sends,
including a frame already read by the audio thread. Previously sent audio cannot
be recalled. Overlapping requests fail immediately. A local UDP send
error or a player stopping before the end of its source fails the
playback. Successful playback does not confirm that anyone heard it.

Consent is evaluated at the first local socket callback. Discord can deliver
encrypted packets before consent. VoiceChat drops them before its ingress
queue, decryption and decoding. Changing consent clears that speaker's pending
packets, decoder state and completed utterances. RTP timestamps do not establish
when a person spoke relative to a menu click. Network or operating system
delays before the callback are outside this boundary.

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

Production accounts, live Discord calls, GPU inference and paid APIs have not
been exercised in this qualification. An operator with access to a disposable
guild and consenting participants can run the following checks. Use distinct
test phrases, an in-memory callback to check each speaker's audio, and a short
local WAV for replies. Record observations using temporary participant labels.

#. Start music and confirm a VoiceChat join reports the existing connection
   while music continues. Release the player and join with VoiceChat.
#. Have each participant opt in. Have two humans speak overlapping distinct phrases, then swap speakers.
   Verify separate user IDs and intelligible 16 kHz utterances. Play a short
   local WAV and confirm the participants can hear it.
#. Mute one participant's hardware microphone, speak a test phrase, then unmute
   and speak a different phrase. Only the second phrase should arrive. Repeat
   with Discord self-mute and server mute. Confirm another human is still
   heard and another bot is ignored.
#. Separately toggle the bot's Discord self-deafen and server-deafen states.
   Check that callbacks stop while each is active and resume with fresh speech
   after it is cleared. Verify that no utterance buffered before deafening is
   delivered on resumption.
#. Keep the bot connected while a third participant joins or leaves. In the
   test harness, compare the session's epoch authenticator before and after in
   memory. Record only whether it changed. To exercise the callback queue,
   hold the callback on an initial utterance and speak a second distinct phrase
   before the membership change. Release the callback after the epoch changes
   and speak a third phrase. Verify that the third phrase arrives without the
   queued second phrase in that or any later callback. The remaining
   participant must also hear a new WAV reply.
#. Move or disconnect the bot while receiving and playing. Rejoin, check that
   old speech is discarded and confirm that Audio can subsequently acquire the
   guild. For capacity testing, repeat at the intended concurrency and record CPU,
   memory, callback latency and audible dropouts.
