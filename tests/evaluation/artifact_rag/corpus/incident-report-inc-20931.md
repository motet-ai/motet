# Incident report INC-20931: Tilbury sorter conveyor outage

**Severity:** 2 (regional service degradation)
**Opened:** 3 March, 05:12 UTC. **Resolved:** 3 March, 11:48 UTC.
**Owner:** Site engineering, Tilbury depot. **Vendor engaged:** Ostrava Automation.

## Summary

The main sorter conveyor at the Tilbury depot stopped at 05:12 and stayed down for six and a half hours. Parcels scheduled on the first two outbound waves were held, and 1,840 consignments missed their collection slot. The cause was a firmware fault in the programmable logic controller that drives the sorter's induction belt: after the overnight update to PLC firmware 3.8.2, the controller raised error code E-4471 (encoder phase mismatch) whenever the belt ran above 1.6 metres per second, and tripped the whole line each time.

## Timeline

- 02:40 Ostrava Automation's remote update service installed PLC firmware 3.8.2 on the induction belt controller as part of the scheduled maintenance window.
- 05:12 First outbound wave started. The sorter ran for 40 seconds, then stopped with E-4471 on the operator panel. The night shift lead restarted the line twice; it tripped both times within a minute.
- 05:35 Site engineering was paged. The on-call engineer confirmed the error code was new (no E-4471 in the previous twelve months of logs) and opened a priority ticket with Ostrava Automation under the support contract.
- 06:50 Ostrava Automation's engineer joined remotely and identified the firmware change as the trigger. The 3.8.2 release changed the encoder sampling interval from 2 ms to 1 ms, which the older Heidenhain encoders on the Tilbury line cannot keep up with above 1.6 m/s.
- 07:20 Decision taken to run the sorter at reduced speed (1.4 m/s) while a rollback was prepared. Throughput was about 60 percent of normal.
- 10:05 Firmware rolled back to 3.7.9 from the controller's recovery partition.
- 10:30 Full-speed test run passed. The line was handed back to operations.
- 11:48 Backlog from the first two waves cleared. Incident closed.

## Impact

- 1,840 consignments missed their first collection slot and moved to the afternoon wave. 212 of them were next-day-guaranteed and were refunded under the service promise, at a cost of £6,360.
- Two trunk departures left Tilbury 90 minutes late. No downstream depot missed a cut-off.
- No injuries and no damage to goods.

## Root cause

Ostrava Automation's 3.8.2 firmware is validated against their current encoder range. The Tilbury induction belt still uses Heidenhain ERN 430 encoders fitted in 2018, which fall outside that range. The vendor's release notes did not list the encoder requirement, and our change record for the maintenance window did not include a hardware compatibility check.

## Corrective actions

1. Ostrava Automation will keep Tilbury on the 3.7.x firmware line until the encoders are replaced. Owner: vendor account manager. Due: done.
2. Replace the ERN 430 encoders on the Tilbury induction belt with the ERN 1387 model the vendor validates against. Owner: site engineering. Due: 30 June. Budget: £18,500, approved.
3. Add a hardware compatibility check to the maintenance change template, so that a firmware update names the encoder and drive models it was validated with. Owner: change manager. Due: 15 April.
4. Keep a tested recovery partition on every PLC. The rollback took three hours because the recovery image on the induction controller was two releases old and had to be rebuilt. Owner: site engineering. Due: 31 May.

## Lessons

The incident lasted longer than it needed to because nobody on site could roll the firmware back without the vendor. The recovery partition is the fix for that. The reduced-speed workaround at 07:20 kept most of the day's volume moving and should be the first move for any future sorter controller fault.
