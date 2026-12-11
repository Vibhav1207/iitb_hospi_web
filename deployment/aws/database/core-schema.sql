-- Empty target only; no drops, no synthetic data. Source: schema_postgres.sql table DDL.
CREATE TABLE public.registrations (
    "Payment ID"     VARCHAR(50)    NOT NULL PRIMARY KEY,
    "Name"           VARCHAR(100)   NOT NULL,
    "Email"          VARCHAR(150)   NULL,
    "Team Name"      VARCHAR(100)   NULL,
    "Phone"          VARCHAR(15)    NULL,
    "Total Males"    INT            NOT NULL DEFAULT 0,
    "Total Females"  INT            NOT NULL DEFAULT 0,
    "Ticket Type"    VARCHAR(50)    NULL,
    "Amount"         NUMERIC(10,2)  NULL,
    "Status"         VARCHAR(30)    NULL,
    "Registered At"  TIMESTAMP(6)   NULL,
    "QR Generated"   VARCHAR(3)     NULL,
    "Merged Into"    VARCHAR(50)    NULL
);

ALTER TABLE public.registrations
    ADD CONSTRAINT fk_registrations_merged_into
    FOREIGN KEY ("Merged Into") REFERENCES public.registrations("Payment ID");

CREATE TABLE public.rooms (
    "Hostel Name"  VARCHAR(50)  NOT NULL,
    "Room Number"  INT          NOT NULL,
    "Hostel Type"  VARCHAR(10)  NOT NULL,
    "Capacity"     INT          NOT NULL,
    "Bed"          INT          NOT NULL,
    "Lock Put"     BOOLEAN      NOT NULL DEFAULT FALSE,
    "Password"     VARCHAR(50)  NULL,
    "Cleaning"     BOOLEAN      NOT NULL DEFAULT FALSE,
    PRIMARY KEY ("Hostel Name", "Room Number")
);

CREATE TABLE public.allocations (
    "Hostel Name"  VARCHAR(50)  NOT NULL,
    "Room Number"  INT          NOT NULL,
    "Mem 1"        VARCHAR(50)  NULL REFERENCES public.registrations("Payment ID"),
    "Mem 2"        VARCHAR(50)  NULL REFERENCES public.registrations("Payment ID"),
    "Mem 3"        VARCHAR(50)  NULL REFERENCES public.registrations("Payment ID"),
    "Mem 4"        VARCHAR(50)  NULL REFERENCES public.registrations("Payment ID"),
    "Mem 5"        VARCHAR(50)  NULL REFERENCES public.registrations("Payment ID"),
    PRIMARY KEY ("Hostel Name", "Room Number"),
    FOREIGN KEY ("Hostel Name", "Room Number") REFERENCES public.rooms("Hostel Name", "Room Number")
);

