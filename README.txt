HOSPI DESK - Techfest hospitality room allotment
=================================================

FILES
  app.py                 backend (Flask) - connects to SQL Server "hospi"
  allocator.py           the room-allotment rules
  templates/index.html   the scan page volunteers use
  reset_allocations.sql  empties Allocations (fresh start)
  requirements.txt       Python packages

ONE-TIME SETUP (on the laptop that has SQL Server)
  1. Install Python 3.10+ from python.org (tick "Add Python to PATH").
  2. Open Command Prompt in this folder and run:
         pip install -r requirements.txt
  3. Check the SQL Server ODBC driver is installed:
         python -c "import pyodbc; print(pyodbc.drivers())"
     You should see 'ODBC Driver 18 for SQL Server'.
     If you only see 'ODBC Driver 17 for SQL Server', change 18 to 17 in app.py (CONN_STR).
     If you see neither, install "ODBC Driver 18 for SQL Server" from Microsoft.
  4. In SSMS, open reset_allocations.sql and press F5.

RUN
     python app.py
  - On this laptop open:  https://localhost:5000
  - On phones/other laptops on the SAME Wi-Fi open:  https://<laptop-IP>:5000
    (find the IP with the command:  ipconfig   -> "IPv4 Address")
  - The browser warns "not secure" the first time: tap Advanced -> Proceed.
    (HTTPS is needed, otherwise phones won't allow the camera.)
  - If other devices can't connect, allow Python through Windows Firewall
    (private networks) when Windows asks.

AT THE DESK
  Scan the QR (or type / USB-scan the Payment ID and press Enter).
  - New booking  -> rooms are allotted and saved; screen shows each member's
                    hostel, room and password, plus who else is in those rooms.
  - Scanned again -> "ALREADY allotted" error + the same room details.
  - Not enough beds -> error, NOTHING is saved for that group.
  Press "Next person" for the next scan.

SETTINGS (top of app.py)
  FILL_ORDER        hostel order for boys / girls
  ONLY_READY_ROOMS  True = only use rooms with Cleaning = 1 and Lock Put = 1

USEFUL SQL
  -- free beds per hostel
  SELECT r.[Hostel Name], r.[Hostel Type],
         SUM(r.Capacity) AS Beds,
         SUM(r.Capacity) - SUM(
            IIF(a.[Mem 1] IS NULL,0,1)+IIF(a.[Mem 2] IS NULL,0,1)+IIF(a.[Mem 3] IS NULL,0,1)
           +IIF(a.[Mem 4] IS NULL,0,1)+IIF(a.[Mem 5] IS NULL,0,1)) AS FreeBeds
  FROM Rooms r LEFT JOIN Allocations a
    ON a.[Hostel Name] = r.[Hostel Name] AND a.[Room Number] = r.[Room Number]
  GROUP BY r.[Hostel Name], r.[Hostel Type];

  -- where is one booking
  SELECT * FROM Allocations
  WHERE 'pay_test_0001' IN ([Mem 1],[Mem 2],[Mem 3],[Mem 4],[Mem 5]);
