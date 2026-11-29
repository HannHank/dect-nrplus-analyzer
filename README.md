# dect-nrplus-analyzer 

This is a very simple spectrum analyzer that lets you check the occupancy of selected `DECTNR+` channels unsing one **nrf9151-dk**. 
I developed most of it during the dect-world-2026 in Munich, where I took my first steps with [hophop](https://github.com/ariel-os/hophop).

To keep my focus on the core Rust implementation and learning hophop, I leaned on Claude to build the graphical terminal application. It works for now, but will definitely need some manual validation later.

## Running the analyzer

```bash
laze build -b nrf9151-dk run | pipx run ./channel-analyzer.py -
```

### Recording and going back

To keep a recording while watching, put `tee` in between (`-i` keeps it writing through Ctrl+C until the board's output ends):

```bash
laze build -b nrf9151-dk run | tee -i capture.log | pipx run ./channel-analyzer.py -
```

Or record in one terminal and watch in another → the analyzer follows the file as it grows, so the viewer can be restarted without losing anything:

```bash
laze build -b nrf9151-dk run > capture.log
pipx run ./channel-analyzer.py capture.log
```

A recording can be played again later, from the start, at the recorded speed or faster:

```bash
pipx run ./channel-analyzer.py --replay --speed 4 capture.log
```

Live or not, you can pause and go back and forth through everything read so far (keys are read from the terminal, so this also works while the log comes in on standard input):

| Key | |
|---|---|
| `space` | pause / play |
| `←` `→` | previous / next RSSI frame; `▸` marks the channel it was on |
| `shift+←` `shift+→`, `PgUp` `PgDn` | 1 s / 10 s back or ahead |
| `Home` `End` | start / newest (live) |
| `g` | go to a time: `90`, `1:30`, or `+5` / `-5` from here |
| `↑` `↓` | select a channel |
| `b` `B` | next / previous time a channel (the selected one, if any) goes busy |
| `/` | search the log with a regex; packets also match their fields, like `from=3a4b`, `network=21`, `ch=1657`, `type=2`, `mcs=1` |
| `n` `N` | next / previous match, or packet if no search is set |
| `+` `-` | play faster / slower |
| `esc` | clear the selection and search |
| `q` | quit |

Long recordings stay manageable: everything read is kept compressed in memory, with the analysis saved every 1000 lines. In a test, an hour of log (about 100 MB of text) took about 20 MB, and jumping anywhere in it about 10 ms.

## Example

<img width="1909" height="463" alt="image" src="https://github.com/user-attachments/assets/8caf2609-c886-4459-91a3-5ff88bd40843" />

This was captured in a controlled environment, where I could only disturb my FritzBox and the connected DECT devices. 
It is quite a nice example, because my demo is blasting over the band 1 (no LBT), and you can actually see how the FritzBox tries to find a free frequency and eventually 
manages to settle down at channel `1657`.

The 4% utilization of channel 1657 is also evidence that this is the FritzBox's beacon, because one beacon takes up 1 of the 24 slots per frame (~4%).
