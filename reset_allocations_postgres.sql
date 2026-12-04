-- Empties the Allocations table so every booking starts un-allotted.
DELETE FROM Allocations;
-- Uncomment the next line if you also want to undo all app group merges (unlock all QRs):
-- UPDATE Registrations SET "Merged Into" = NULL;
