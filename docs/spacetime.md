# Space-time visualizer

The visualizer maps where people and family groups in the default tree lived over time. Use the year slider to select a range or play through the years. The map distinguishes recorded events from inferred locations and can show home ranges, moves, and neighbourhoods. Pick a person as the root to view their ancestral groups, or click a point for the person's timeline and family details. Inferred locations and map halos show uncertainty, not exact addresses.

## Enable the visualizer

Add this block to the genealogy bus agent's configuration and restart the agent:

```yaml
visualizer:
  enabled: true
  host: "127.0.0.1"
  port: 8790
```

The visualizer is disabled unless enabled in the configuration. The Tolltop deployment template enables it. Keep the listener bound to loopback: the server has no built-in authentication. Private people are omitted by default.

## Open it through SSH

On your computer, run:

```sh
ssh -L 8790:localhost:8790 tolltop-ai
```

Keep the SSH session open, then visit [http://localhost:8790/](http://localhost:8790/). The map loads its basemap tiles from OpenStreetMap, so the browser still needs internet access for the basemap.
