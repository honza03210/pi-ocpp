# evpartner e-Vision Flex Ultra: configuration keys

Probed on 2026-12-06 through the Pi (`POST /api/chargers/9/config/probe`, one `GetConfiguration`
with a single key name per request). Charger: AEFA "Home OCPP", firmware `SW:A1B_2.9-HW:B07_0.5`,
serial 102606194357.

## How this charger answers

- It **leaves unknown keys out** of the answer instead of listing them in `unknownKey`
  (as OCPP 1.6 requires), so "not in the answer" is read as "not supported".
- It **matches names loosely**: asking for `MeterValuesSampledDataMaxLength` returned
  `MeterValuesSampledData`, and `FreeChargingIdTag` returned `FreeCharging`. A key seems to
  match when the requested name starts with it.
- **Asking for `ResetRetries` rebooted it.** It answered `{"status": "Accepted"}` (the answer to a
  Reset), then disconnected and sent a fresh BootNotification about 45 s later. The probe now
  refuses names that start like a command (reset, unlock, clear, stop, start…).
- Asking for all keys (an empty `GetConfiguration`) is safe; the page and the Pi use that.

## Supported (11 keys, the same as the "all keys" answer)

| Key | Access | Value | Meaning |
|---|---|---|---|
| `ChargePointId` | read-write | `9` | Its id towards the Pi. |
| `ChargeRate` | read-write | `16` | Current it gives the car, 6–16 A. The Pi limits through this; it has no end time. `0` is refused (`Rejected`, tested 2026-12-18 while charging), so a pause has to stop the session. |
| `ConnectionTimeOut` | read-write | `60` | Seconds it waits for a start after plug-in. |
| `CsmsWebsocketUrl` | read-write | `ws://192.168.0.189:9000` | The Pi's OCPP address. |
| `FreeCharging` | read-write | `true` | Charges on plug-in without a card (Plug & Charge). This is what makes it charge when the Pi is down. |
| `HeartbeatInterval` | read-write | `300` | Seconds between check-ins when idle. |
| `LocalRfidHex` | read-write | `false` | Card numbers in hex. |
| `MeterValueSampleInterval` | read-write | `20` | Seconds between readings while charging. |
| `MeterValuesSampledData` | read-write | `Energy.Active.Import.Register,Power.Active.Import,Voltage.L1,Current.Import.L1,Voltage.L2,Current.Import.L2,Voltage.L3,Current.Import.L3,Temperature` | What each reading contains (it also measures temperature). |
| `NumberOfConnectors` | read-only | `1` |  |
| `SupportedFeatureProfiles` | read-only | `Core,RemoteTrigger,SmartCharging` | Claims SmartCharging, but none of its keys exist and profiles have no effect (see README). |

## Not supported

**Core (OCPP 1.6):** `AllowOfflineTxForUnknownId`, `AuthorizationCacheEnabled`, `AuthorizeRemoteTxRequests`, `BlinkRepeat`, `ClockAlignedDataInterval`, `ConnectorPhaseRotation`, `ConnectorPhaseRotationMaxLength`, `GetConfigurationMaxKeys`, `LightIntensity`, `LocalAuthorizeOffline`, `LocalPreAuthorize`, `MaxEnergyOnInvalidId`, `MeterValuesAlignedData`, `MeterValuesAlignedDataMaxLength`, `MinimumStatusDuration`, `StopTxnAlignedData`, `StopTxnAlignedDataMaxLength`, `StopTxnSampledData`, `StopTxnSampledDataMaxLength`, `TransactionMessageAttempts`, `TransactionMessageRetryInterval`, `UnlockConnectorOnEVSideDisconnect`, `WebSocketPingInterval`; matched loosely: MeterValuesSampledDataMaxLength (→ MeterValuesSampledData), SupportedFeatureProfilesMaxLength (→ SupportedFeatureProfiles)

**Local Auth List Management:** `LocalAuthListEnabled`, `LocalAuthListMaxLength`, `SendLocalListMaxLength`

**Reservation:** `ReserveConnectorZeroSupported`

**Smart Charging:** `ChargeProfileMaxStackLevel`, `ChargingScheduleAllowedChargingRateUnit`, `ChargingScheduleMaxPeriods`, `ConnectorSwitch3to1PhaseSupported`, `MaxChargingProfilesInstalled`

**Security extension (1.6 whitepaper):** `AdditionalRootCertificateCheck`, `AuthorizationKey`, `CertificateSignedMaxChainSize`, `CertificateStoreMaxLength`, `CpoName`, `SecurityProfile`

**Common vendor keys:** `CentralSystemURL`, `OcppServerUrl`, `ServerURL`, `ChargeBoxId`, `ChargePointSerialNumber`, `FirmwareVersion`, `MaxChargingCurrent`, `MaxCurrent`, `MaxCurrentLimit`, `MinChargingCurrent`, `ChargingCurrent`, `CurrentLimit`, `OutputCurrent`, `RatedCurrent`, `MaxPower`, `ChargingPower`, `PowerLimit`, `PhaseCount`, `Phases`, `PlugAndCharge`, `PlugAndChargeEnabled`, `AutoStart`, `AutoCharge`, `FreeVend`, `FreeVendEnabled`, `FreeVendIdTag`, `FreeModeActive`, `ChargingMode`, `Mode`, `WorkMode`, `Timer`, `TimerEnabled`, `TimerStart`, `TimerEnd`, `ChargingTimer`, `ScheduledCharging`, `ScheduleEnabled`, `ChargingSchedule`, `ScheduleStart`, `ScheduleEnd`, `StartTime`, `EndTime`, `DelayCharging`, `DelayedCharging`, `DelayStart`, `OffPeakCharging`, `OffPeak`, `OffPeakStart`, `OffPeakEnd`, `PeakTime`, `ValleyCharging`, `ReserveTime`, `AppointmentTime`, `Appointment`, `BookingTime`, `TotalEnergy`, `TotalEnergyWh`, `EnergyTotal`, `TotalKwh`, `TotalChargedEnergy`, `AccumulatedEnergy`, `Odometer`, `MeterTotal`, `LifetimeEnergy`, `ChargeCount`, `SessionCount`, `Language`, `DisplayLanguage`, `Brightness`, `DisplayBrightness`, `ScreenTimeout`, `Volume`, `Buzzer`, `LedBrightness`, `Rfid`, `RfidEnabled`, `RfidMode`, `AuthMode`, `AuthorizationMode`, `LoadBalancing`, `DynamicLoadBalancing`, `MaxHomeCurrent`, `HouseCurrent`, `CtClamp`, `Earthing`, `EarthCheck`, `GroundCheck`, `PenFault`, `RcdTest`, `Temperature`, `MaxTemperature`, `WifiSsid`, `WifiName`, `BluetoothName`, `NtpServer`, `TimeZone`, `Timezone`, `TimeOffset`, `DaylightSaving`; matched loosely: FreeChargingIdTag (→ FreeCharging)

What that means:

- **No charging schedule, timer or off-peak keys** of any common name: the Pi does all timing.
- **No lifetime energy total**: the energy register counts per session (0 Wh when idle).
- **No Smart Charging keys** (`ChargeProfileMaxStackLevel` etc.) although it lists the profile.
- No local card list, reservations, security profiles or load balancing over OCPP.

## Not tested

- `ResetRetries`: rebooted the charger (see above).
- `StopTransactionOnEVSideDisconnect`, `StopTransactionOnInvalidId`: asked while it was
  rebooting, so no answer; now refused by the probe because they start with "stop".
