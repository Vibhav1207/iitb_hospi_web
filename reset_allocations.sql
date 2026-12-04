-- Empties the Allocations table so every booking starts un-allotted.
-- Run this in SSMS before testing (and again before the real event).
USE hospi;
GO
DELETE FROM Allocations;
-- Uncomment the next line if you also want to undo all app group merges (unlock all QRs):
-- UPDATE Registrations SET [Merged Into] = NULL;
GO
SELECT COUNT(*) AS [Allocations left] FROM Allocations;   -- should be 0
