<p align="center"><a href="README.md">Русский</a> · <strong>English</strong></p>

![AliceGPT — the white ChatGPT knot inside Alice’s purple circle](assets/alicegpt.png)

# AliceGPT

**“Alice, call Asya.”**

Asya is what I call ChatGPT at home. I wanted to say those three words, hear a little chime, and start talking. No phone, no hunting for the right tab, no walking over to my laptop to click a single button. So I wrote a browser extension to click it for me.

I also didn’t want everyone in the room to hear whatever else was playing on my laptop. That’s why only the call goes to my Yandex Station.

> For now, I support the setup I use at home — **Arch Linux, KDE Plasma, PipeWire, and a Yandex Station Light 2**. Other setups will probably need some tweaking. I’d love to hear what else you get it running on.

[Setup guide](SETUP.md) · [Custom instructions for ChatGPT](SETUP.md#как-я-настроил-chatgpt-для-колонки) · [License](LICENSE)

These documents are in Russian.

## What happens when I make a “call”

I can start a call in two ways. I can launch an Alice skill or ask Alice to turn on a virtual smart home device. Think of a smart plug with a voice chat plugged into it. The code registers it as a switch.

Either way, the request goes to a Python server on my laptop. The skill gets an immediate reply, “Starting up, give me ten seconds.” While Alice is saying that, the server connects to the speaker over Bluetooth and launches Chrome or Chromium with a separate profile. My [extension](extension/) opens ChatGPT Voice. When it’s ready, the speaker plays a chime.

**I hear ChatGPT through the speaker, and ChatGPT hears me through the laptop mic.** That last part matters if your laptop is in another room. I set the call’s browser stream to 150% volume. Music, games, and notifications keep playing through their usual devices.

![Alice skill or smart home → laptop server → browser extension. Audio flows from the microphone through ChatGPT Voice to the Station.](assets/call-en.png)

## How ChatGPT hangs up

One piece of the setup lives in my ChatGPT account. I use custom instructions to tell ChatGPT how to talk to me over the speaker and what to say when I ask it to do something. I’ve included [an example in the setup guide](SETUP.md#как-я-настроил-chatgpt-для-колонки).

Say I ask what’s slowing down my laptop. ChatGPT says, “I’m checking the computer.” The extension picks up the phrase in the reply, the server passes the task to an agent, and the result comes back to the chat so I can hear it read aloud.

The extension listens for **Russian phrases in ChatGPT’s replies**. The English translations below explain what they mean.

| What ChatGPT says | What AliceGPT does |
| --- | --- |
| «Проверяю компьютер» (“Checking the computer”) | Asks the agent to check CPU load, memory, temperature, and other system stats |
| «Ищу в YouTube звуки дождя» (“Searching YouTube for rain sounds”) | Sends the video search request to Antigravity |
| «Передаю агенту, открой Firefox» (“Passing this to the agent, open Firefox”) | Sends everything after «передаю агенту» to Antigravity |
| «Ставлю паузу» or «Убираю паузу» (“Pausing” or “Resuming”) | Controls the media player through `playerctl` |
| «Кладу трубку» (“Hanging up”) | Ends the call |

You can say goodbye however you like. ChatGPT has to say «Кладу трубку» for the extension to hang up. Even a close alternative like «Бросаю трубку» won’t work yet.

**Antigravity** handles tasks on my laptop. There’s no Codex integration yet. If you’d use one, open an issue and tell me what you’d like Codex to do during a call. That’ll help me decide what to build next.

> The extension can trigger an action even when ChatGPT is just quoting a command. Before connecting an agent, take a look at [its rules](AGENT_RULES.md) and [the scripts it can run](tools/). Those include commands that can shut down your computer.

## Making it your own

I built AliceGPT around my laptop and my speaker. If you need to rewrite half of it to get it working with another Station model or Linux distribution, go for it. Let me know what you changed if you can. It might save the next person with the same hardware a few hours.

You can share your version for free. Link back to the original repository, credit the original author, and explain what you changed. You may not sell AliceGPT or modified versions, remove the original credit, or pass my work off as your own. See the [license](LICENSE) for the full terms.
