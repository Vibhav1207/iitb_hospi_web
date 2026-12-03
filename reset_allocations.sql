-- Empties the Allocations table so every booking starts un-allotted.
-- Run this in SSMS before testing (and again before the real event).
USE hospi;
GO
DELETE FROM Allocations;
GO
SELECT COUNT(*) AS [Allocations left] FROM Allocations;   -- should be 0
