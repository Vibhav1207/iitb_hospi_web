-- Run this in SSMS once on your existing "hospi" database
-- to add support for app group merging (QR locking).
USE hospi;
GO

IF COL_LENGTH('dbo.Registrations', 'Merged Into') IS NULL
BEGIN
    ALTER TABLE dbo.Registrations
    ADD [Merged Into] VARCHAR(50) NULL;

    ALTER TABLE dbo.Registrations
    ADD CONSTRAINT FK_Registrations_MergedInto
        FOREIGN KEY ([Merged Into]) REFERENCES dbo.Registrations([Payment ID]);
END
GO
