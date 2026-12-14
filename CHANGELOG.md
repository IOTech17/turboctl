# Changelog

## 1.4.1

- AMD: fixes a GPU hang (black screen, failed GPU reset) on a Ryzen 7 H 255 laptop. The
  BIOS sends its power limits to the SMU through the same mailbox and registers as turboctl,
  on charger and battery events (every minute or two on this laptop, even with nothing
  plugged in or out), and turboctl's next message right after one could hang the SMU, and the
  GPU with it. turboctl now leaves the SMU alone for 10 s after each charger or battery event,
  writes raised limits back only 10 s after finding them raised, sends a message only once
  the mailbox has answered the previous one, and sends nothing more until the next boot if
  the SMU stops answering
- AMD: `turboctl-watch` checks the limits after each charger or battery event and every 30 s,
  instead of every 3 s; the window reads the SMU once a second instead of three times
- AMD: the profiles no longer depend on how the laptop started. Started on battery, a Ryzen 7
  H 255 reports lower factory limits (38 W instead of 42 W), and `cool` became 24 W instead
  of 27 W; turboctl now keeps the factory limits of the last start on mains and uses them

## 1.4.0

- Intel hybrid CPUs, Alder Lake to Panther Lake (tested on a Core Ultra X7 358H): PL1,
  PL2, PL1 window and max frequency, plus the throttle temperature where the firmware
  leaves it unlocked. Their turbo ratios and undervolt are left to the firmware. `cool`
  is 55 % of the factory PL1, PL2 10 W above it for 8 s: the tested laptop ships with
  65 W / 95 W and reached 98 °C within 17 s; with `cool` it stays at 83 °C
- Hybrid Intel, custom profile: a max frequency and a number of active cores for each core
  type (P, E and LP-E). Cores are switched off from the last one of each type; CPU 0, a
  P-core, always stays on. The other profiles keep every core on at its full frequency.
  Before sleep, a new turboctl-sleep.service brings every core back online (a sleep with
  cores off froze the tested laptop); the profile is applied again on resume
- Intel: a throttle temperature locked by the firmware (bit 31 of MSR 0x1A2) is shown as
  locked instead of failing to apply

## 1.3.2

- The check after each boot never ran since 1.1.1: the interval setting cleared it.
  It runs again, 5 minutes to an hour after boot. Run `sudo turboctl update` once to
  get this release; the interval setting is rewritten by the update

## 1.3.1

- Updates also wait while a script in `/etc/turboctl/update-hold.d/` says the machine is
  busy (any exit status other than 0, or no answer within 30 s): for benchmarks and other
  work that a second without turbo would spoil

## 1.3.0

- Automatic updates wait while a game runs under GameMode: installing restarts the
  service, which turns turbo off for about a second
- The *PL1 averaged over* slider stops only on the durations the CPU can hold
  (1 to 8 s, then 10, 12, 14, 16, 20, 24 and 28 s on an i7-5700HQ)
- On battery, the active limit is read once a second instead of 10 times
- `uninstall.sh` sets the undervolt back to 0 mV: the offset outlives a warm reboot

## 1.2.1

- Intel: an undervolt of 0 mV, the default, made the CPU go back to its factory turbo
  ratios, while MSR 0x1AD still read the profile's ratios; re-applying the profile did not
  help. The ratios are now written again after each undervolt write

## 1.2.0

- Intel: PL2 and the PL1 time window can be set in the custom profile. With the factory
  28 s window and 58 W PL2, the CPU can run well above its PL1 for several seconds and
  overshoot the throttle temperature; lowering both keeps the power close to PL1.
  The other profiles, and custom settings saved before, keep the factory values
- The active limit shows every limit hit during the last second (read 10 times a second),
  not only the one in force at the instant of the reading

## 1.1.1

- Updates are also checked 5 minutes after each boot, so a laptop that was off finds them
- Update interval in the window: every 12 hours, daily, weekly, monthly or never
  (`turboctl update-interval`); the choice is kept across updates and reinstalls

## 1.1.0

- AMD Ryzen: turbo and max frequency on amd-pstate and acpi-cpufreq; sustained power
  and throttle temperature through the SMU on Ryzen 6000/7035, 7040/8040 and 200 series
  (tested on a Ryzen 7 H 255). `turboctl-watch.service` lowers the power limits again
  when the firmware raises them (power profile change, charger plugged in or out)
- Automatic updates for installs made with `install.sh`: a daily timer installs newer
  releases signed with the release key; `turboctl update`; `AUTO_UPDATE=0` to opt out.
  The window restarts in the new version
- Language selector in the window (system default, English, Français), saved in
  `~/.config/turboctl/gui.json`; the window and tray menu switch at once
- The services stay enabled when the distribution resets services to its presets
  (a Solus update disabled them): `80-turboctl.preset`

## 1.0.0

First public release.

- Profiles `off`, `cool`, `stock` and `custom`, derived from each CPU's factory limits
- Turbo ratios per active core, PL1 (MCHBAR mirror, MSR fallback), throttle temperature
- Undervolt from 0 to −100 mV with a crash guard and a stability test (`uvtest`)
- systemd service that reapplies the limits at boot and after sleep
- GTK 3 window and StatusNotifierItem tray icon, English and French
- Intel Core 4th to 10th generation, up to 8 cores (tested on Broadwell)
