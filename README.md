# iitb_hospi_web

## Registration CSV import

Sign in as an administrator at `/desk`, open **Registrations**, and use **Download CSV template** or upload a UTF-8 CSV directly. The required columns are `Payment ID`, `Name`, `Total Males`, and `Total Females`. Optional columns are `Email`, `Team Name`, `Phone`, `Ticket Type`, `Amount`, `Status`, and `Registered At`. Each row is one booking; the male and female counts are the number of people in that booking. Every booking needs a unique Payment ID and at least one person.

The upload validates the entire file before saving. It adds new bookings and updates existing bookings with the same Payment ID. Bookings omitted from a later file remain in the database. QR generation and merge state are managed by the server and cannot be changed by CSV. Male/female counts of an allotted booking cannot be changed through an upload.

After the first successful upload, PostgreSQL becomes the registration source. Subsequent Google Sheets pulls and webhooks skip registration rows, and pushes do not create or update a Registrations tab. Room and allotment Sheet sync continues. This source setting is stored in `public.app_settings`; existing installations should run `migrate_runtime_tables.sql` before enabling the feature.
